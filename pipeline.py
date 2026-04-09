#!/usr/bin/env python3
"""
デイトレーダー note 自動生成パイプライン
毎朝8:15 cronで実行される
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

# --- パス設定 ---
DAYTRADER_DIR = Path(__file__).parent
OUTPUT_DIR    = DAYTRADER_DIR / "output"
CHARTS_DIR    = OUTPUT_DIR / "charts"
OUTPUT_DIR.mkdir(exist_ok=True)
CHARTS_DIR.mkdir(exist_ok=True)

# 既存パイプラインの .env を流用
load_dotenv(Path.home() / "investment-content-auto/.env")

# chart_generator を stock-analysis-auto から import
sys.path.insert(0, str(Path.home() / "stock-analysis-auto/src"))
sys.path.insert(0, str(Path.home() / "investment-content-auto/src"))

import yfinance as yf

TODAY     = datetime.date.today()
TODAY_STR = TODAY.strftime("%-m月%-d日")   # macOS: 4月9日 形式


# ── 1. 市場データ取得 ──────────────────────────────────────

def get_market_data() -> dict:
    """主要指数・為替・商品をyfinanceで取得"""
    tickers = {
        "日経225":            "^N225",
        "日経先物（夜間）":    "NIY=F",
        "SP500":              "^GSPC",
        "NASDAQ":             "^IXIC",
        "ドル円":              "USDJPY=X",
        "原油先物(WTI)":       "CL=F",
        "VIX（恐怖指数）":     "^VIX",
        "米10年国債利回り":    "^TNX",
    }
    data = {}
    for name, ticker in tickers.items():
        try:
            hist = yf.Ticker(ticker).history(period="5d", interval="1d").dropna()
            if hist.empty:
                continue
            last = float(hist["Close"].iloc[-1])
            prev = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else last
            chg  = (last - prev) / prev * 100 if prev else 0.0
            data[name] = {
                "last":    round(last, 2),
                "prev":    round(prev, 2),
                "chg_pct": round(chg,  2),
            }
        except Exception as e:
            print(f"  [WARN] {name} 取得失敗: {e}")
    return data


# ── 2. 売買代金上位銘柄取得 ────────────────────────────────

def _fetch_kabutan_trading_value(n: int = 50) -> list[dict]:
    """株探から売買代金上位n銘柄を取得（真の売買代金ランキング）"""
    base_url = "https://kabutan.jp/warning/trading_value_ranking"
    headers  = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120"}
    stocks   = []
    seen     = set()

    for page in range(1, 4):  # 1〜3ページ（各約20件）
        url = base_url if page == 1 else f"{base_url}?page={page}"
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for row in soup.select("table tbody tr"):
                cells = row.select("td")
                if len(cells) < 3:
                    continue
                code_text = cells[0].get_text(strip=True)
                # コード: 4桁数字 or 英数混在（285Aなど）
                m = re.match(r"(\d{3,4}[A-Z]?)", code_text)
                if not m:
                    continue
                code = m.group(1)
                name = cells[1].get_text(strip=True)
                if code not in seen and name:
                    seen.add(code)
                    stocks.append({"name": name, "code": code})
            if len(stocks) >= n:
                break
            time.sleep(0.5)
        except Exception as e:
            print(f"  [WARN] 株探p{page}取得失敗: {e}")
            break

    return stocks[:n]


def _fetch_minkabu_volume(n: int = 20) -> list[dict]:
    """minkabuから前日売買代金上位を取得"""
    url     = "https://minkabu.jp/stock/popular_volume"
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        stocks = []
        # minkabu の売買代金ランキングテーブル
        for row in soup.select("table.md_table tbody tr"):
            cells = row.select("td")
            if len(cells) < 3:
                continue
            # セル構成: 順位 | 銘柄名/コード | 株価 | ...
            name_cell = cells[1]
            name = name_cell.get_text(" ", strip=True)
            code_match = re.search(r"(\d{4})", name)
            if not code_match:
                # 別セルからコード探索
                for c in cells:
                    m = re.search(r"(\d{4})", c.get_text())
                    if m:
                        code_match = m
                        break
            if code_match:
                code = code_match.group(1)
                # 名前からコードを除去
                clean_name = re.sub(r"\d{4}", "", name).strip()
                stocks.append({"name": clean_name or name, "code": code})
            if len(stocks) >= n:
                break
        return stocks
    except Exception as e:
        print(f"  [WARN] minkabu取得失敗: {e}")
        return []


def _fetch_yahoo_finance_ranking(n: int = 20) -> list[dict]:
    """Yahoo!ファイナンスの出来高ランキングをフォールバックで取得"""
    url = "https://finance.yahoo.co.jp/stocks/ranking/volume?market=all&term=daily&page=1"
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        stocks = []
        # tr 要素内テキストから「銘柄名 + 4桁コード + 市場」パターンを抽出
        for row in soup.select("tr"):
            text = row.get_text(" ", strip=True)
            m = re.search(r'^(.+?)\s+(\d{4})\s+(?:東証|名証|福証|札証)', text)
            if m:
                name = m.group(1).strip()
                code = m.group(2)
                if name and code not in [s["code"] for s in stocks]:
                    stocks.append({"name": name, "code": code})
            if len(stocks) >= n:
                break
        return stocks
    except Exception as e:
        print(f"  [WARN] Yahoo ランキング取得失敗: {e}")
        return []


def get_top_volume_stocks(n: int = 50) -> list[dict]:
    """売買代金上位銘柄を取得（株探優先 → Yahoo出来高 → 固定フォールバック）"""
    # 株探：真の売買代金ランキング（ETFも含む）
    stocks = _fetch_kabutan_trading_value(n)
    if not stocks:
        stocks = _fetch_yahoo_finance_ranking(n)
    if not stocks:
        print("  [WARN] スクレイピング全失敗。固定銘柄を使用")
        stocks = [
            {"name": "キオクシア",             "code": "285A"},
            {"name": "トヨタ自動車",           "code": "7203"},
            {"name": "ソニーグループ",         "code": "6758"},
            {"name": "東京エレクトロン",       "code": "8035"},
            {"name": "ソフトバンクグループ",   "code": "9984"},
            {"name": "三菱UFJフィナンシャル", "code": "8306"},
            {"name": "信越化学工業",           "code": "4063"},
            {"name": "アドバンテスト",         "code": "6857"},
        ]
    return stocks[:n]


# ── 3. 株価取得（個別） ────────────────────────────────────

def get_stock_price(code: str) -> dict:
    """個別銘柄の直近株価・前日比を取得"""
    try:
        hist = yf.Ticker(f"{code}.T").history(period="5d", interval="1d").dropna()
        if hist.empty:
            return {}
        last = float(hist["Close"].iloc[-1])
        prev = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else last
        chg  = (last - prev) / prev * 100 if prev else 0.0
        vol  = int(hist["Volume"].iloc[-1])
        return {"last": round(last), "prev": round(prev), "chg_pct": round(chg, 2), "volume": vol}
    except Exception as e:
        print(f"  [WARN] {code} 株価取得失敗: {e}")
        return {}


# ── 4. 市場コンテキスト構築 ───────────────────────────────

def build_market_context(market_data: dict, top_stocks: list[dict]) -> str:
    """Claude に渡す【本日の市場データ】テキストを構築"""
    lines = [f"【本日の市場データ】（{TODAY_STR} 朝8時時点）\n"]

    lines.append("■ 主要指数・為替・商品（前日比）")
    for name, d in market_data.items():
        sign = "+" if d["chg_pct"] >= 0 else ""
        lines.append(f"  {name}: {d['last']:,}  ({sign}{d['chg_pct']:.2f}%)")

    lines.append("\n■ 前日売買代金上位銘柄（上位15銘柄）")
    for i, s in enumerate(top_stocks[:15], 1):
        px = get_stock_price(s["code"])
        if px:
            sign = "+" if px["chg_pct"] >= 0 else ""
            lines.append(
                f"  {i:2d}. {s['name']}（{s['code']}）: "
                f"{px['last']:,}円  ({sign}{px['chg_pct']:.2f}%)  "
                f"出来高: {px['volume']:,}"
            )
        else:
            lines.append(f"  {i:2d}. {s['name']}（{s['code']}）: 株価取得失敗")

    return "\n".join(lines)


# ── 5. セクター動向画像生成（Pillow） ─────────────────────

def _get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """ヒラギノフォントを優先して取得"""
    candidates = [
        "/System/Library/Fonts/ヒラギノ角ゴシック W7.ttc" if bold
        else "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/Library/Fonts/Arial Unicode MS.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def generate_sector_image(body: str, output_path: str) -> str | None:
    """
    記事本文から強いセクター・弱いセクターを抽出し、
    Pillowで視覚的なセクター動向画像を生成する（1920×420px）。
    """
    strong_m = re.search(r'強いセクター[：:]\s*(.+)', body)
    weak_m   = re.search(r'弱いセクター[：:]\s*(.+)', body)
    if not strong_m or not weak_m:
        return None

    strong_list = [s.strip() for s in re.split(r'[・、,、/／]', strong_m.group(1)) if s.strip()]
    weak_list   = [s.strip() for s in re.split(r'[・、,、/／]', weak_m.group(1))   if s.strip()]
    if not strong_list and not weak_list:
        return None

    W, H = 1920, 420
    BG       = (15, 18, 35)
    UP_COL   = (38, 166, 154)   # teal（買い）
    DOWN_COL = (239, 83, 80)    # red（売り）
    TEXT_COL = (220, 220, 220)
    DIM_COL  = (100, 105, 130)

    img  = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # --- 背景グラデーション ---
    for y in range(H):
        factor = 1.0 + (y / H) * 0.15
        r = min(255, int(BG[0] * factor))
        g = min(255, int(BG[1] * factor))
        b = min(255, int(BG[2] * factor))
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    mid = W // 2

    # --- 中央区切り線 ---
    draw.line([(mid, 20), (mid, H - 20)], fill=(50, 55, 80), width=2)

    font_hd   = _get_font(52, bold=True)
    font_item = _get_font(38)
    font_arr  = _get_font(60, bold=True)

    def draw_side(x_start: int, x_end: int, label: str, items: list[str],
                  header_col: tuple, arrow: str):
        """左右どちらかの半分にセクターリストを描画"""
        cx = (x_start + x_end) // 2

        # ヘッダー背景バー
        draw.rectangle([(x_start + 30, 20), (x_end - 30, 100)], fill=header_col)

        # 矢印＋ラベル
        arrow_font = _get_font(56, bold=True)
        label_font = _get_font(44, bold=True)
        draw.text((cx - 160, 28), arrow, font=arrow_font, fill=(255, 255, 255))
        draw.text((cx - 80,  32), label, font=label_font, fill=(255, 255, 255))

        # セクターリスト
        y_cur = 120
        for item in items[:6]:
            # 丸ポイント
            draw.ellipse([(x_start + 60, y_cur + 14), (x_start + 84, y_cur + 38)],
                         fill=header_col)
            draw.text((x_start + 98, y_cur), item, font=font_item, fill=TEXT_COL)
            bbox = draw.textbbox((0, 0), item, font=font_item)
            y_cur += (bbox[3] - bbox[1]) + 16

    # 左：強いセクター
    draw_side(0, mid, "強いセクター", strong_list, UP_COL, "↑")
    # 右：弱いセクター
    draw_side(mid, W,  "弱いセクター", weak_list,   DOWN_COL, "↓")

    # 日付ウォーターマーク
    wm_font = _get_font(28)
    draw.text((W - 320, H - 48), TODAY_STR + " デイトレード",
              font=wm_font, fill=DIM_COL)

    img.save(output_path)
    print(f"  セクター動向画像生成: {output_path}")
    return output_path


# ── 6. チャート生成 ────────────────────────────────────────

def generate_charts(code: str) -> tuple[str | None, str | None]:
    """日足・1時間足チャートを生成してパスを返す"""
    try:
        from chart_generator import generate_daily_chart, generate_1h_chart
        symbol       = f"{code}.T"
        daily_path,  _ = generate_daily_chart(symbol, code, str(CHARTS_DIR))
        hourly_path, _ = generate_1h_chart(symbol, code, str(CHARTS_DIR))
        return daily_path, hourly_path
    except Exception as e:
        print(f"  [WARN] {code} チャート生成失敗: {e}")
        return None, None


# ── 6. 記事生成（Claude CLI） ─────────────────────────────

CLAUDE_BIN = "/opt/homebrew/bin/claude"


def run_claude(prompt: str, timeout: int = 360) -> str:
    """Claude CLI でテキスト生成（CLAUDECODE環境変数を除去してネスト回避）"""
    try:
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        result = subprocess.run(
            [CLAUDE_BIN, "--dangerously-skip-permissions", "-p", prompt],
            capture_output=True, text=True, timeout=timeout,
            env=env,
        )
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        print("  [ERROR] Claude CLI タイムアウト")
        return ""
    except Exception as e:
        print(f"  [ERROR] Claude CLI 失敗: {e}")
        return ""


ARTICLE_PROMPT_TEMPLATE = """\
あなたはプロの株式デイトレーダーです。
以下の【本日の市場データ】を分析し、デイトレード初心者向けnote記事を作成してください。

{market_context}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【記事作成の絶対ルール】
1. 提供データ内の銘柄・数値のみ使用。AIの過去記憶・推測による捏造は絶対禁止。
2. 買い目線1銘柄・空売り目線1銘柄を必ず選定する。
3. 【銘柄選定の制限】売買代金上位50位以内の銘柄のみ選定すること。
   ETF・レバレッジ型ETF（コード1360・1570等）、株価10円以下の超低位株は除外すること。
4. 専門用語には（〇〇のこと）と補足を入れる。
5. 「絶対上がる」「確実」などの断定表現は避ける。
6. スマホで読みやすいよう適度に改行する。
7. 絵文字・記号（📊📈📉⚠️など）は一切使用禁止。
8. 「─────」「━━━━━」などの横罫線・区切り線は一切使用禁止。
9. __IMAGE_0__ 〜 __IMAGE_4__ のマーカーは指定した位置に必ず出力すること（削除・移動禁止）。

━━━━━━━━━━━━━━━━━━━━━━━
【出力フォーマット（この形式・この見出し文字列を厳守）】
※ ## は大見出し（H2）、### は小見出し（H3）として使う

【タイトル】
9時までに見ておきたい、今日注目したいデイトレ銘柄2選（{today_str}版）

## 今日の市場ムードとセクター動向

[日経225・日経先物・SP500・NASDAQの値動きから本日の全体見立てを3〜4文で。本日発表予定の重要指標があれば言及]

## 強いセクターと弱いセクター

強いセクター：[〇〇・〇〇・〇〇（「・」区切りで列挙）]
弱いセクター：[〇〇・〇〇・〇〇（「・」区切りで列挙）]
__IMAGE_0__
[なぜそのセクターが強い/弱いのかを、本日の市場データ（ドル円・原油・米金利・米株の動き）に基づいて論理的に解説する。3〜5文でエビデンスを示しながら「ドル円が〇〇円台まで上昇しているため輸出関連に追い風」「原油が〇ドル台で推移しているためエネルギーセクターに資金流入」のように具体的な数値を用いて説明すること。]

## [銘柄名]（[証券コード]） - 買い目線

### なぜ今日注目なのか
[提供データに基づく選定理由。同セクター他銘柄ではなくこれを選んだ理由も含める]

### 現在の状況（トレンド）
[提供データから読み取れる直近の価格動向]

### 日足チャート
__IMAGE_1__
[日足の分析テキスト。移動平均・トレンド・MACD等に言及]

### 1時間足チャート
__IMAGE_2__
[1時間足の分析テキスト。直近の短期トレンドに言及]

注目価格帯：[具体的な価格帯（〇〇円付近での反発・ブレイクなど）]
初心者へのアドバイス：[ワンポイント助言。損切りラインや深追い禁止など]

## [銘柄名]（[証券コード]） - 下落警戒

### なぜ下落に警戒なのか
[提供データに基づく選定理由]

### 現在の状況（トレンド）
[提供データから読み取れる直近の価格動向]

### 日足チャート
__IMAGE_3__
[日足の分析テキスト]

### 1時間足チャート
__IMAGE_4__
[1時間足の分析テキスト]

注目価格帯：[〇〇円付近での上値の重さに注目]
初心者へのアドバイス：空売りはリスクが高いため、初心者は「この銘柄の買いは避ける」という様子見の判断も正解です。

## 今日の注意点・イベント
[本日の経済指標発表・重要イベントのスケジュール（本日の東京・NY市場で注意すべきこと）]

※本記事は情報提供を目的としており、投資勧誘ではありません。投資判断は必ずご自身で行ってください。
"""


def generate_article(market_context: str) -> str:
    prompt = ARTICLE_PROMPT_TEMPLATE.format(
        market_context=market_context,
        today_str=TODAY_STR,
    )
    return run_claude(prompt)


# ── 7. 記事から証券コードを抽出 ───────────────────────────

def extract_codes(article: str) -> list[str]:
    """H2見出し行から証券コードを抽出（本文中の言及コードを誤って拾わないよう）"""
    # H2見出しの「銘柄名（コード） - 買い目線/下落警戒」から優先抽出
    codes = re.findall(
        r'^## .+?（(\d{3,4}[A-Z]?)）\s*[-－]\s*(?:買い目線|下落警戒)',
        article, re.MULTILINE
    )
    if not codes:
        # フォールバック: ETF除外して全文検索
        etf_codes = {'1360', '1570', '1321', '1306', '1308', '2558', '2559'}
        all_codes = re.findall(r'（(\d{3,4}[A-Z]?)）', article)
        seen_fb: set[str] = set()
        codes = []
        for c in all_codes:
            if c not in seen_fb and c not in etf_codes:
                seen_fb.add(c)
                codes.append(c)
    seen, result = set(), []
    for c in codes:
        if c not in seen:
            seen.add(c)
            result.append(c)
        if len(result) >= 2:
            break
    return result


def verify_article_codes(body: str, codes: list[str]) -> bool:
    """記事H2見出しのコードとチャート生成対象コードが一致するか検証"""
    h2_codes = re.findall(
        r'^## .+?（(\d{3,4}[A-Z]?)）\s*[-－]\s*(?:買い目線|下落警戒)',
        body, re.MULTILINE
    )
    if set(h2_codes[:2]) != set(codes[:2]):
        print(f"  [WARN] コード不一致: H2見出し={h2_codes[:2]}, チャート生成対象={codes[:2]}")
        return False
    print(f"  [OK] コード検証: H2見出し={h2_codes[:2]} == チャート対象={codes[:2]}")
    return True


# ── 8. チャート生成とimage_pathsの構築 ───────────────────

def build_image_paths(codes: list[str]) -> list[str]:
    """
    2銘柄分のチャートを生成し、__IMAGE_N__ と対応する順序で image_paths を返す。
    順序: code1日足, code1 1h, code2日足, code2 1h
    プロンプトで Claude が __IMAGE_0__〜__IMAGE_3__ を正しい位置に出力済みの前提。
    """
    image_paths: list[str] = []

    for code in codes[:2]:
        daily_path, hourly_path = generate_charts(code)
        image_paths.append(daily_path  or "")
        image_paths.append(hourly_path or "")

    # パスが空の要素を除去しつつ、後続の post_to_note が期待する
    # __IMAGE_N__ のインデックスとの対応を保持するため None → 空文字で保持
    return image_paths


def fix_missing_markers(body: str) -> str:
    """
    Claude が __IMAGE_N__ を出力しなかった場合のフォールバック補完。
    - __IMAGE_0__: 弱いセクター行の直後（セクター画像）
    - __IMAGE_1__: 1銘柄目「### 日足チャート」の直後
    - __IMAGE_2__: 1銘柄目「### 1時間足チャート」の直後
    - __IMAGE_3__: 2銘柄目「### 日足チャート」の直後
    - __IMAGE_4__: 2銘柄目「### 1時間足チャート」の直後
    """
    # セクター画像（__IMAGE_0__）: 弱いセクター行の直後
    if '__IMAGE_0__' not in body:
        body = re.sub(
            r'(弱いセクター[：:].+\n)',
            r'\1__IMAGE_0__\n',
            body, count=1
        )

    # チャート画像（__IMAGE_1__〜__IMAGE_4__）
    daily_heads  = list(re.finditer(r'(### 日足チャート\n)', body))
    hourly_heads = list(re.finditer(r'(### 1時間足チャート\n)', body))

    # インデックス: 1銘柄目日足=1, 1銘柄目1h=2, 2銘柄目日足=3, 2銘柄目1h=4
    mapping = []
    if len(daily_heads)  > 0: mapping.append((daily_heads[0].end(),  1))
    if len(hourly_heads) > 0: mapping.append((hourly_heads[0].end(), 2))
    if len(daily_heads)  > 1: mapping.append((daily_heads[1].end(),  3))
    if len(hourly_heads) > 1: mapping.append((hourly_heads[1].end(), 4))

    # 後ろから挿入すれば前方インデックスがずれない
    for pos, idx in sorted(mapping, key=lambda x: x[0], reverse=True):
        marker = f"__IMAGE_{idx}__\n"
        if f"__IMAGE_{idx}__" not in body:
            body = body[:pos] + marker + body[pos:]

    return body


def remove_sector_text_lines(body: str) -> str:
    """
    セクター画像（__IMAGE_0__）生成後、テキストの「強いセクター：〜」「弱いセクター：〜」行を削除。
    画像で視覚的に表示済みのため、テキスト行は不要。
    """
    body = re.sub(r'^強いセクター[：:].+\n?', '', body, flags=re.MULTILINE)
    body = re.sub(r'^弱いセクター[：:].+\n?', '', body, flags=re.MULTILINE)
    return body


# ── 9. タイトル抽出・本文クリーニング ─────────────────────

def parse_title_and_body(article: str) -> tuple[str, str]:
    """記事テキストからタイトルと本文を分離"""
    default_title = f"9時までに見ておきたい、今日注目したいデイトレ銘柄2選（{TODAY_STR}版）"
    title = default_title

    # 【タイトル】行の次行がタイトル
    m = re.search(r'【タイトル】\s*\n(.+)', article)
    if m:
        title = m.group(1).strip()

    # 【タイトル】行と次のタイトル行を本文から除去
    body = re.sub(r'【タイトル】\s*\n.+\n?', '', article)
    body = body.strip()

    return title, body


# ── メイン ────────────────────────────────────────────────

def main():
    ts_start = datetime.datetime.now()
    print(f"=== デイトレーダーnoteパイプライン開始 {ts_start:%Y-%m-%d %H:%M:%S} ===")

    # 1. 市場データ取得
    print("\n[1/5] 市場データ取得...")
    market_data = get_market_data()
    if not market_data:
        print("  [ERROR] 市場データ取得失敗。終了します。")
        return

    # 2. 売買代金上位銘柄取得
    print("[2/5] 売買代金上位銘柄取得...")
    top_stocks = get_top_volume_stocks(20)
    print(f"  取得件数: {len(top_stocks)}")

    # 3. 市場コンテキスト構築
    print("[3/5] 市場コンテキスト構築...")
    market_context = build_market_context(market_data, top_stocks)
    print(f"\n--- 市場データ ---\n{market_context}\n---\n")

    # 4. 記事生成
    print("[4/5] Claude CLIで記事生成...")
    article_raw = generate_article(market_context)
    if not article_raw:
        print("  [ERROR] 記事生成失敗。終了します。")
        return
    print(f"  生成文字数: {len(article_raw)}")

    # 5. タイトル・本文分離
    title, body = parse_title_and_body(article_raw)
    print(f"  タイトル: {title}")

    # 6. 証券コード抽出（H2見出しから）・チャート生成
    codes = extract_codes(body)
    print(f"[5/5] チャート生成... 対象: {codes}")
    # コード検証（H2見出しと一致するか確認）
    verify_article_codes(body, codes)
    image_paths = build_image_paths(codes)   # [code1日足, code1 1h, code2日足, code2 1h]
    chart_paths_valid = [p for p in image_paths if p]
    print(f"  チャート画像: {len(chart_paths_valid)} 枚")

    # 6b. セクター動向画像生成（Pillow）
    # プロンプトで Claude が __IMAGE_0__=sector, __IMAGE_1__〜4__=charts を出力する設計
    sector_img_path = str(OUTPUT_DIR / f"sector_{TODAY.strftime('%Y%m%d')}.png")
    sector_path = generate_sector_image(body, sector_img_path)

    # Claudeが __IMAGE_N__ を出力しなかった場合はフォールバック補完
    body = fix_missing_markers(body)
    # セクター画像で視覚表示済みのため、テキストの「強いセクター：〜」「弱いセクター：〜」行を削除
    body = remove_sector_text_lines(body)

    # image_paths: [sector, code1日足, code1 1h, code2日足, code2 1h]（__IMAGE_0__〜4__に対応）
    if sector_path:
        image_paths_valid = [sector_path] + chart_paths_valid
        print(f"  セクター画像: {sector_path}")
    else:
        image_paths_valid = chart_paths_valid

    # 7. JSON保存
    date_str  = TODAY.strftime("%Y%m%d")
    json_path = OUTPUT_DIR / f"daytrader_{date_str}.json"
    article_data = {
        "title":       title,
        "body":        body,
        "tags":        ["デイトレード", "株式投資", "日本株", "テクニカル分析", "初心者"],
        "image_paths": image_paths_valid,
        "market_data": market_data,
        "top_stocks":  [s["name"] + "(" + s["code"] + ")" for s in top_stocks[:15]],
        "generated_at": ts_start.isoformat(),
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(article_data, f, ensure_ascii=False, indent=2)
    print(f"  JSON保存: {json_path}")

    # 8. note に下書き保存
    # カバー画像：デスクトップの固定サムネイルを優先、なければ先頭画像
    COVER_IMAGE = Path.home() / "Desktop/投資画像/デイトレ.png"
    cover_path = str(COVER_IMAGE) if COVER_IMAGE.exists() else (image_paths_valid[0] if image_paths_valid else None)

    print("\nnoteに下書き保存...")
    try:
        from post_to_note import post_article
        note_url = post_article(
            title       = title,
            body        = body,
            image_paths = image_paths_valid,
            tags        = article_data["tags"],
            headless    = False,
            cover_path  = cover_path,
            price       = 0,
            auto_publish= False,
        )
        print(f"  ✅ note下書き保存完了: {note_url}")
    except Exception as e:
        print(f"  [ERROR] note投稿失敗: {e}")
        import traceback; traceback.print_exc()

    ts_end = datetime.datetime.now()
    print(f"\n=== パイプライン完了 {ts_end:%H:%M:%S}（所要時間: {(ts_end - ts_start).seconds}秒）===")


if __name__ == "__main__":
    main()
