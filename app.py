from flask import Flask, jsonify, render_template
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import os
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

app = Flask(__name__)

# 台彩官方多節點 API（優先走 apislb 負載平衡節點，失敗自動切換主站）
OFFICIAL_PAGE = "https://apislb." + "taiwanlottery" + ".com/lotto/result/bingo_bingo/"
API_BASES = [
    "https://apislb." + "taiwanlottery" + ".com/TLCAPIWeB/Lottery/",
    "https://api." + "taiwanlottery" + ".com/TLCAPIWeB/Lottery/",
]
LATEST_API = API_BASES[0] + "LatestBingoResult"
HISTORY_API = API_BASES[0] + "BingoResult"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": "https://apislb." + "taiwanlottery" + ".com",
    "Referer": OFFICIAL_PAGE,
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


def _create_session():
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


SESSION = _create_session()
CACHE = {"updated": 0.0, "draws": []}
CACHE_SECONDS = 45
TAIPEI = ZoneInfo("Asia/Taipei")


class LotteryAPIError(RuntimeError):
    """Official API or response-format error."""


def _request_json(endpoint_name, params=None):
    """自動輪詢 apislb 與 api 官方節點，降低海外主機被擋機率。"""
    last_error = None
    for base in API_BASES:
        url = base + endpoint_name
        try:
            response = SESSION.get(url, params=params, headers=HEADERS, timeout=15)
        except requests.RequestException as exc:
            last_error = f"連線台彩節點失敗：{exc}"
            continue

        if response.status_code != 200:
            last_error = f"台灣彩券官方 API HTTP {response.status_code}"
            continue

        content_type = response.headers.get("Content-Type", "").lower()
        body = response.text.lstrip()
        if "json" not in content_type and not body.startswith("{"):
            last_error = "官方 API 回傳的不是 JSON（可能是維護頁或阻擋）。"
            continue

        try:
            payload = response.json()
        except ValueError:
            last_error = "官方 API 回應內容不是有效 JSON。"
            continue

        if (
            isinstance(payload, dict)
            and payload.get("rtCode") == 0
            and isinstance(payload.get("content"), dict)
        ):
            return payload["content"]

        last_error = f"台彩 API 回報錯誤：{payload.get('rtMsg') or payload.get('rtCode')}"

    raise LotteryAPIError(last_error or "無法從台灣彩券官方節點取得資料。")


def _int_number(value, field):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise LotteryAPIError(f"官方資料欄位 {field} 不是有效整數。")
    if not 1 <= number <= 80:
        raise LotteryAPIError(f"官方資料欄位 {field} 超出 01–80 範圍。")
    return number


def _normalize_numbers(values, field):
    if not isinstance(values, list) or len(values) != 20:
        raise LotteryAPIError(f"官方資料欄位 {field} 應有20個號碼。")
    numbers = [_int_number(v, field) for v in values]
    if len(set(numbers)) != 20:
        raise LotteryAPIError(f"官方資料欄位 {field} 出現重複號碼。")
    return numbers


def _extract_date_time(item, fallback_date=""):
    """從 API 欄位解析開獎日期 (YYYY-MM-DD) 與時間 (HH:MM)。"""
    raw_dt = item.get("dDate") or item.get("openDate") or ""
    date_part = fallback_date
    time_part = ""

    if isinstance(raw_dt, str) and len(raw_dt) >= 10:
        date_part = raw_dt[:10]
        if len(raw_dt) >= 16 and raw_dt[10] in ("T", " "):
            candidate_time = raw_dt[11:16]
            if candidate_time != "00:00":
                time_part = candidate_time

    if not time_part:
        raw_time = str(item.get("drawTime") or item.get("openTime") or "").strip()
        if len(raw_time) >= 5 and ":" in raw_time:
            time_part = raw_time[:5]

    return date_part, time_part


def _fill_missing_draw_times(draws, latest):
    """補齊每一期的開獎日期與時間 (HH:MM)。"""
    latest_term = int(latest["term"])
    latest_dt = None
    if latest.get("date") and latest.get("time"):
        try:
            latest_dt = datetime.strptime(
                f"{latest['date']} {latest['time']}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=TAIPEI)
        except ValueError:
            latest_dt = None

    for draw in draws:
        term_int = int(draw["term"])
        if draw.get("date") and draw.get("time"):
            draw["datetime_label"] = f"{draw['date']} {draw['time']}"
            continue

        if latest_dt is not None:
            term_diff = latest_term - term_int
            estimated_dt = latest_dt - timedelta(minutes=term_diff * 5)
            if estimated_dt.strftime("%Y-%m-%d") == draw["date"]:
                draw["time"] = estimated_dt.strftime("%H:%M")

        draw["datetime_label"] = (
            f"{draw['date']} {draw['time']}" if draw.get("time") else draw["date"]
        )


def _parse_bingo_item(item, fallback_date="", fallback_time=""):
    if not isinstance(item, dict):
        raise LotteryAPIError("歷史開獎資料項目不是物件。")

    term = item.get("drawTerm")
    if term is None or not str(term).strip().isdigit():
        raise LotteryAPIError("歷史開獎資料缺少有效 drawTerm。")

    sorted_numbers = _normalize_numbers(item.get("bigShowOrder"), "bigShowOrder")
    draw_order = _normalize_numbers(item.get("openShowOrder"), "openShowOrder")

    if set(sorted_numbers) != set(draw_order):
        raise LotteryAPIError(f"第 {term} 期 bigShowOrder 與 openShowOrder 號碼集合不一致。")

    super_number = item.get("bullEyeTop")
    if super_number is not None:
        super_number = _int_number(super_number, "bullEyeTop")
        if super_number != draw_order[-1]:
            raise LotteryAPIError(f"第 {term} 期 bullEyeTop 與第20個開出號碼不一致。")

    draw_date, draw_time = _extract_date_time(item, fallback_date=fallback_date)
    if not draw_time and fallback_time:
        draw_time = fallback_time

    return {
        "term": str(term).strip(),
        "date": draw_date,
        "time": draw_time,
        "datetime_label": f"{draw_date} {draw_time}".strip(),
        "numbers": sorted(sorted_numbers),
        "draw_order": draw_order,
        "super_number": super_number,
    }


def fetch_latest_draw():
    content = _request_json("LatestBingoResult")
    post = content.get("lotteryBingoLatestPost")
    if not isinstance(post, dict):
        raise LotteryAPIError("最新開獎 API 缺少 lotteryBingoLatestPost。")

    date_time = post.get("dDate")
    if not isinstance(date_time, str) or len(date_time) < 16:
        raise LotteryAPIError("最新開獎 API 的 dDate 日期時間格式不正確。")

    prize_num = post.get("prizeNum") or {}
    latest_item = {
        "drawTerm": post.get("drawTerm"),
        "dDate": date_time,
        "bigShowOrder": post.get("bigShowOrder"),
        "openShowOrder": post.get("openShowOrder"),
        "bullEyeTop": prize_num.get("bullEye") if isinstance(prize_num, dict) else None,
    }
    return _parse_bingo_item(
        latest_item,
        fallback_date=date_time[:10],
        fallback_time=date_time[11:16],
    )
def fetch_draws(force=False):
    now = time.time()
    if not force and CACHE["draws"] and now - CACHE["updated"] < CACHE_SECONDS:
        return CACHE["draws"], ""

    latest = fetch_latest_draw()
    latest_term = int(latest["term"])
    latest_date = datetime.strptime(latest["date"], "%Y-%m-%d").date()

    by_term = {latest["term"]: latest}
    for day_offset in range(0, 4):
        if len(by_term) >= 10:
            break
        query_date = (latest_date - timedelta(days=day_offset)).isoformat()
        content = _request_json(
            "BingoResult",
            params={
                "openDate": query_date,
                "pageNum": 1,
                "pageSize": 250,
            },
        )
        items = content.get("bingoQueryResult")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise LotteryAPIError("歷史 API 的 bingoQueryResult 不是陣列。")

        for item in items:
            draw = _parse_bingo_item(item, fallback_date=query_date)
            term_int = int(draw["term"])
            if term_int < latest_term:
                by_term[draw["term"]] = draw
            elif term_int == latest_term and not latest.get("time") and draw.get("time"):
                by_term[draw["term"]] = draw

    draws = sorted(by_term.values(), key=lambda d: int(d["term"]), reverse=True)[:10]
    if len(draws) != 10:
        raise LotteryAPIError(
            f"官方歷史 API 目前只回傳 {len(draws)} 期有效開獎資料，尚不足10期；"
            "系統不會使用其他網站或虛構資料補齊。"
        )

    for idx in range(len(draws) - 1):
        curr_term = int(draws[idx]["term"])
        next_term = int(draws[idx + 1]["term"])
        if curr_term - next_term != 1:
            raise LotteryAPIError(
                f"開獎期別不連續（第 {curr_term} 期與第 {next_term} 期之間有缺漏），已中止計算以確保分析正確。"
            )

    _fill_missing_draw_times(draws, latest)

    for draw in draws:
        if len(draw["numbers"]) != 20 or len(set(draw["numbers"])) != 20:
            raise LotteryAPIError(f"第 {draw['term']} 期號碼驗證失敗。")
        if not draw.get("term") or not draw.get("date"):
            raise LotteryAPIError("開獎期別或日期欄位缺失。")

    CACHE["updated"] = now
    CACHE["draws"] = draws
    return draws, ""


def _build_grid_lines():
    rows = [[r * 10 + c + 1 for c in range(10)] for r in range(8)]
    cols = [[r * 10 + c + 1 for r in range(8)] for c in range(10)]
    diagonals = []

    for start_col in range(10):
        line = []
        r, c = 0, start_col
        while r < 8 and c < 10:
            line.append(r * 10 + c + 1)
            r += 1
            c += 1
        if len(line) >= 4:
            diagonals.append(line)

    for start_row in range(1, 8):
        line = []
        r, c = start_row, 0
        while r < 8 and c < 10:
            line.append(r * 10 + c + 1)
            r += 1
            c += 1
        if len(line) >= 4:
            diagonals.append(line)

    for start_col in range(10):
        line = []
        r, c = 0, start_col
        while r < 8 and c >= 0:
            line.append(r * 10 + c + 1)
            r += 1
            c -= 1
        if len(line) >= 4:
            diagonals.append(line)

    for start_row in range(1, 8):
        line = []
        r, c = start_row, 9
        while r < 8 and c >= 0:
            line.append(r * 10 + c + 1)
            r += 1
            c -= 1
        if len(line) >= 4:
            diagonals.append(line)

    return rows, cols, diagonals


def analyze_patterns(draws):
    if len(draws) != 10:
        return {"rows": [], "columns": [], "diagonals": [], "top_patterns": []}

    rows, cols, diagonals = _build_grid_lines()
    weights = [1.60 - i * 0.09 for i in range(10)]
    total_weight = sum(weights)

    def score_lines(lines, category, label_prefix):
        results = []
        for idx, line in enumerate(lines, start=1):
            per_draw = [len(set(draw["numbers"]) & set(line)) for draw in draws]
            weighted_hits = sum(hits * weights[i] for i, hits in enumerate(per_draw))
            expected_hits = total_weight * len(line) * 0.25
            ratio = weighted_hits / expected_hits if expected_hits else 1.0
            recent_hits = sum(per_draw[:3])
            results.append({
                "category": category,
                "label": f"{label_prefix}{idx}",
                "numbers": line,
                "length": len(line),
                "weighted_hits": round(weighted_hits, 2),
                "expected_hits": round(expected_hits, 2),
                "ratio": round(ratio, 2),
                "recent3_hits": recent_hits,
                "hit_counts": per_draw,
            })
        return results

    row_stats = score_lines(rows, "row", "橫列 ")
    col_stats = score_lines(cols, "column", "直行 ")
    diag_stats = score_lines(diagonals, "diagonal", "斜線 ")
    all_stats = row_stats + col_stats + diag_stats
    top = sorted(all_stats, key=lambda x: (x["ratio"], x["recent3_hits"]), reverse=True)[:8]

    def public_line(item):
        return {
            "category": item["category"],
            "label": item["label"],
            "numbers": item["numbers"],
            "length": item["length"],
            "ratio": item["ratio"],
            "recent3_hits": item["recent3_hits"],
            "hit_counts": item["hit_counts"],
        }

    return {
        "rows": [public_line(x) for x in row_stats],
        "columns": [public_line(x) for x in col_stats],
        "diagonals": [public_line(x) for x in diag_stats],
        "top_patterns": [public_line(x) for x in top],
    }


def predict(draws):
    if len(draws) != 10:
        return []

    counts = Counter()
    weighted_frequency = {n: 0.0 for n in range(1, 81)}
    weights = [1.60 - i * 0.09 for i in range(10)]
    for index, draw in enumerate(draws):
        for number in draw["numbers"]:
            counts[number] += 1
            weighted_frequency[number] += weights[index]

    pattern_data = analyze_patterns(draws)
    line_groups = {
        "row": (pattern_data["rows"], 0.18),
        "column": (pattern_data["columns"], 0.18),
        "diagonal": (pattern_data["diagonals"], 0.12),
    }
    pattern_bonus = {n: 0.0 for n in range(1, 81)}
    pattern_signals = {n: [] for n in range(1, 81)}

    for category, (lines, category_weight) in line_groups.items():
        best_for_number = {n: (0.0, None) for n in range(1, 81)}
        for line in lines:
            excess = max(0.0, min(1.5, line["ratio"] - 1.0))
            recent_factor = 1.0 + min(line["recent3_hits"], 8) / 20.0
            contribution = excess * recent_factor
            for number in line["numbers"]:
                if contribution > best_for_number[number][0]:
                    best_for_number[number] = (contribution, line)
        for number, (contribution, line) in best_for_number.items():
            pattern_bonus[number] += contribution * category_weight
            if line and contribution > 0:
                pattern_signals[number].append(line["label"])

    mean_frequency = sum(weighted_frequency.values()) / 80.0
    ranked_items = []
    for number in range(1, 81):
        frequency_component = weighted_frequency[number] / mean_frequency if mean_frequency else 0.0
        score = frequency_component + pattern_bonus[number]
        ranked_items.append((number, score))

    ranked = sorted(ranked_items, key=lambda item: (item[1], counts[item[0]], -item[0]), reverse=True)
    selected = sorted(number for number, _ in ranked[:20])
    score_map = dict(ranked_items)
    return [
        {
            "number": number,
            "count": counts[number],
            "score": round(score_map[number], 3),
            "signals": pattern_signals[number],
        }
        for number in selected
    ]


def build_response(force=False):
    draws, _ = fetch_draws(force=force)
    predictions = predict(draws)
    pattern_analysis = analyze_patterns(draws)
    latest_draw = draws[0] if draws else {}
    return {
        "ok": True,
        "source_url": OFFICIAL_PAGE,
        "api_latest": LATEST_API,
        "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
        "latest_term": latest_draw.get("term", ""),
        "latest_date": latest_draw.get("date", ""),
        "latest_time": latest_draw.get("time", ""),
        "draws": draws,
        "prediction": predictions,
        "pattern_analysis": pattern_analysis,
        "sample_size": len(draws),
        "prediction_ready": len(predictions) == 20,
        "error": "",
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/data", methods=["GET"])
def api_data():
    try:
        return jsonify(build_response(force=False)), 200
    except Exception as exc:
        app.logger.exception("取得官方開獎資料失敗")
        return jsonify({
            "ok": False,
            "source_url": OFFICIAL_PAGE,
            "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
            "draws": [],
            "prediction": [],
            "pattern_analysis": {"rows": [], "columns": [], "diagonals": [], "top_patterns": []},
            "sample_size": 0,
            "prediction_ready": False,
            "error": str(exc),
        }), 502


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    try:
        return jsonify(build_response(force=True)), 200
    except Exception as exc:
        app.logger.exception("手動更新官方開獎資料失敗")
        return jsonify({
            "ok": False,
            "source_url": OFFICIAL_PAGE,
            "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
            "draws": [],
            "prediction": [],
            "pattern_analysis": {"rows": [], "columns": [], "diagonals": [], "top_patterns": []},
            "sample_size": 0,
            "prediction_ready": False,
            "error": str(exc),
        }), 502


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({
        "ok": True,
        "version": "6.3.6",
        "message": "Flask API is running",
    }), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

