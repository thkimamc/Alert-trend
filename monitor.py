#!/usr/bin/env python3
"""
미국주식 장기추세 경보기 (VIX · RSI)

- 5분마다 실행되어 VIX와 관심종목 RSI를 확인하고, 기준을 넘으면 휴대폰으로 알립니다.
- 같은 등급은 한 번만 알립니다(중복 방지). 값이 기준 아래로 충분히 내려가면 다시 무장됩니다.
- 표준 라이브러리만 사용합니다(설치할 패키지 없음).

알림 채널(환경변수로 켜고 끔, 설정된 것만 사용):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID        모든 알림 기록용
  PUSHOVER_USER_KEY, PUSHOVER_APP_TOKEN       자는 중 깨우기용(무음모드 뚫기, 확인할 때까지 반복)
  NTFY_TOPIC (선택: NTFY_SERVER)              무료 대안(안드로이드에서 방해금지 우회 가능)

사용법:
  python monitor.py                 # 정상 실행(1회 점검)
  python monitor.py --dry-run       # 알림·상태 저장 없이 계산 결과만 출력
  python monitor.py --test          # 각 채널로 테스트 알림 발송(긴급 포함)
  python monitor.py --mock-vix 41   # VIX 값을 가정해서 동작 확인
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0 (compatible; trend-alert/1.0)"}
FETCH_FAIL_ALERT_AFTER = 6  # 연속 6회(약 30분) 시세 조회 실패 시 경고


# ───────────────────────── 시세 ─────────────────────────
def _yahoo_chart(symbol: str, params: dict) -> dict:
    q = urllib.parse.urlencode(params)
    sym = urllib.parse.quote(symbol)
    last_err = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{sym}?{q}"
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
            res = data["chart"]["result"]
            if res:
                return res[0]
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"{symbol} 조회 실패: {last_err}")


def latest_price(symbol: str) -> tuple[float, datetime]:
    """프리·애프터 포함 가장 최근 가격."""
    r = _yahoo_chart(symbol, {"range": "1d", "interval": "5m", "includePrePost": "true"})
    ts = r.get("timestamp") or []
    closes = (r.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    for t, c in zip(reversed(ts), reversed(closes)):
        if c is not None:
            return float(c), datetime.fromtimestamp(t, timezone.utc)
    meta = r["meta"]
    return float(meta["regularMarketPrice"]), datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc)


def daily_closes(symbol: str) -> list[tuple[str, float]]:
    r = _yahoo_chart(symbol, {"range": "1y", "interval": "1d"})
    ts = r.get("timestamp") or []
    closes = r["indicators"]["quote"][0]["close"]
    out = []
    for t, c in zip(ts, closes):
        if c is not None:
            out.append((datetime.fromtimestamp(t, timezone.utc).astimezone(ET).date().isoformat(), float(c)))
    return out


def rsi_wilder(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        raise ValueError("RSI 계산에 데이터 부족")
    gains, losses = [], []
    for a, b in zip(closes[:-1], closes[1:]):
        d = b - a
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def live_rsi(symbol: str, period: int) -> tuple[float, float]:
    """일봉 RSI. 오늘(프리·애프터 포함) 최신가를 마지막 봉으로 반영."""
    bars = daily_closes(symbol)
    price, at = latest_price(symbol)
    today = at.astimezone(ET).date().isoformat()
    closes = [c for _, c in bars]
    if bars and bars[-1][0] == today:
        closes[-1] = price
    else:
        closes.append(price)
    return rsi_wilder(closes, period), price


def session_label(now: datetime) -> str:
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return "주말 휴장"
    m = et.hour * 60 + et.minute
    if 4 * 60 <= m < 9 * 60 + 30:
        return "프리장"
    if 9 * 60 + 30 <= m < 16 * 60:
        return "본장"
    if 16 * 60 <= m < 20 * 60:
        return "애프터장"
    return "장외"


# ───────────────────────── 알림 ─────────────────────────
def _post(url: str, data: dict | bytes, headers: dict | None = None) -> None:
    body = data if isinstance(data, bytes) else urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={**UA, **(headers or {})}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def notify(title: str, message: str, priority: str = "normal", dry_run: bool = False) -> list[str]:
    """priority: normal | high | emergency. 설정된 채널 모두로 발송, 성공한 채널 이름 반환."""
    icon = {"normal": "🔔", "high": "⚠️", "emergency": "🚨"}[priority]
    if dry_run:
        print(f"[DRY-RUN 알림:{priority}] {title}\n{message}\n")
        return ["dry-run"]
    sent, env = [], os.environ

    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        try:
            text = f"{icon} {title}\n\n{message}"
            if priority == "emergency":
                text = f"🚨🚨🚨 {title} 🚨🚨🚨\n\n{message}"
            _post(f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/sendMessage",
                  {"chat_id": env["TELEGRAM_CHAT_ID"], "text": text})
            sent.append("telegram")
        except Exception as e:  # noqa: BLE001
            print("텔레그램 실패:", e, file=sys.stderr)

    if env.get("PUSHOVER_USER_KEY") and env.get("PUSHOVER_APP_TOKEN"):
        p = {"normal": 0, "high": 1, "emergency": 2}[priority]
        data = {"token": env["PUSHOVER_APP_TOKEN"], "user": env["PUSHOVER_USER_KEY"],
                "title": f"{icon} {title}", "message": message, "priority": p}
        if p == 2:
            # 확인 버튼을 누를 때까지 30초마다 1시간 동안 반복. 기본 사운드는 사이렌.
            data.update({"retry": 30, "expire": 3600, "sound": env.get("PUSHOVER_SOUND", "siren")})
        try:
            _post("https://api.pushover.net/1/messages.json", data)
            sent.append("pushover")
        except Exception as e:  # noqa: BLE001
            print("Pushover 실패:", e, file=sys.stderr)

    if env.get("NTFY_TOPIC"):
        server = env.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        p = {"normal": "3", "high": "4", "emergency": "5"}[priority]
        try:
            _post(f"{server}/{env['NTFY_TOPIC']}", message.encode("utf-8"),
                  {"Title": urllib.parse.quote(f"{title}"), "Priority": p,
                   "Tags": "rotating_light" if p == "5" else "chart_with_upwards_trend"})
            sent.append("ntfy")
        except Exception as e:  # noqa: BLE001
            print("ntfy 실패:", e, file=sys.stderr)

    if not sent:
        print(f"[알림 채널 미설정 또는 전부 실패] {title}: {message}", file=sys.stderr)
    return sent


# ───────────────────────── 등급 판정(중복 방지) ─────────────────────────
def level_up(value: float, levels: list[dict], stored: int, gap: float) -> tuple[int, int | None]:
    """값이 커질수록 위험한 지표(VIX, 과열 RSI). (새 상태, 알릴 등급 or None)."""
    cur = -1
    for i, lv in enumerate(levels):
        if value >= lv["at"]:
            cur = i
    if cur > stored:
        return cur, cur
    while stored >= 0 and value < levels[stored]["at"] - gap:  # 충분히 내려와야 재무장
        stored -= 1
    return max(stored, cur), None


def level_down(value: float, levels: list[dict], stored: int, gap: float) -> tuple[int, int | None]:
    """값이 작아질수록 신호인 지표(과매도 RSI)."""
    cur = -1
    for i, lv in enumerate(levels):
        if value <= lv["at"]:
            cur = i
    if cur > stored:
        return cur, cur
    while stored >= 0 and value > levels[stored]["at"] + gap:
        stored -= 1
    return max(stored, cur), None


# ───────────────────────── 메인 ─────────────────────────
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def run(args) -> int:
    cfg = load_json(CONFIG_PATH, None)
    state = load_json(STATE_PATH, {}) if not args.fresh else {}
    now = datetime.now(timezone.utc)
    stamp = f"{now.astimezone(KST):%m/%d %H:%M} KST · {session_label(now)}"
    dry = args.dry_run
    summary: list[str] = []

    # ── VIX ──
    vcfg = cfg["vix"]
    vs = state.setdefault("vix", {"level": -1, "calm_armed": False, "fail": 0})
    try:
        if args.mock_vix is not None:
            vix, vix_at = args.mock_vix, now
        else:
            vix, vix_at = latest_price(vcfg["symbol"])
        vs["fail"] = 0
        summary.append(f"VIX {vix:.2f}")
        new, fire = level_up(vix, vcfg["levels"], vs["level"], vcfg["reset_gap"])
        if fire is not None:
            lv = vcfg["levels"][fire]
            notify(f"VIX {vix:.2f} · {lv['name']}",
                   f"{lv['message']}\n\n기준 {lv['at']} 이상 · {stamp}\n시세 시각 {vix_at.astimezone(KST):%H:%M} KST",
                   lv["priority"], dry)
        vs["level"] = new
        if vcfg.get("low_levels"):
            low_new, low_fire = level_down(vix, vcfg["low_levels"], vs.get("low", -1), vcfg.get("low_reset_gap", 1.0))
            if low_fire is not None:
                lv = vcfg["low_levels"][low_fire]
                notify(f"VIX {vix:.2f} · {lv['name']}",
                       f"{lv['message']}\n\n기준 {lv['at']} 이하 · {stamp}\n시세 시각 {vix_at.astimezone(KST):%H:%M} KST",
                       lv["priority"], dry)
            vs["low"] = low_new
        if new >= 0:
            vs["calm_armed"] = True
        if vs.get("calm_armed") and vix < vcfg["calm_below"]:
            notify(f"VIX {vix:.2f} · 안정", f"{vcfg['calm_message']}\n\n{stamp}", "normal", dry)
            vs["calm_armed"] = False
    except Exception as e:  # noqa: BLE001
        vs["fail"] = vs.get("fail", 0) + 1
        print("VIX 오류:", e, file=sys.stderr)
        if vs["fail"] == FETCH_FAIL_ALERT_AFTER:
            notify("경보기 점검 필요", f"VIX 시세를 {FETCH_FAIL_ALERT_AFTER}회 연속 가져오지 못했습니다.\n{e}", "high", dry)

    # ── RSI ──
    rcfg = cfg["rsi"]
    rstate = state.setdefault("rsi", {})
    for sym in rcfg["symbols"]:
        s = rstate.setdefault(sym, {"os": -1, "ob": -1})
        try:
            rsi, price = live_rsi(sym, rcfg["period"])
            summary.append(f"{sym} RSI {rsi:.1f} (${price:,.2f})")
            new, fire = level_down(rsi, rcfg["oversold"], s["os"], rcfg["reset_gap"])
            if fire is not None:
                lv = rcfg["oversold"][fire]
                notify(f"{sym} {lv['name']} · RSI {rsi:.1f}",
                       f"{lv['message']}\n현재가 ${price:,.2f}\n\n{stamp}", lv["priority"], dry)
            s["os"] = new
            new, fire = level_up(rsi, rcfg["overbought"], s["ob"], rcfg["reset_gap"])
            if fire is not None:
                lv = rcfg["overbought"][fire]
                notify(f"{sym} {lv['name']} · RSI {rsi:.1f}",
                       f"{lv['message']}\n현재가 ${price:,.2f}\n\n{stamp}", lv["priority"], dry)
            s["ob"] = new
        except Exception as e:  # noqa: BLE001
            print(f"{sym} 오류:", e, file=sys.stderr)

    # ── 생존 신호(하루 1회) ──
    hb = cfg.get("heartbeat", {})
    today_kst = now.astimezone(KST).date().isoformat()
    if hb.get("enabled") and now.astimezone(KST).hour == hb.get("hour_kst", 22) \
            and state.get("heartbeat_date") != today_kst:
        notify("경보기 정상 작동 중", "\n".join(summary) or "시세 없음", "normal", dry)
        state["heartbeat_date"] = today_kst

    print(stamp, "|", " · ".join(summary))
    if not dry:
        STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def send_tests() -> int:
    ok = notify("테스트 · 일반", "경보기 알림 테스트(일반)입니다.", "normal")
    time.sleep(1)
    ok += notify("테스트 · 긴급", "VIX 40 경보와 같은 긴급 알림입니다. 확인 버튼을 눌러 멈추세요.", "emergency")
    print("발송 성공 채널:", ok or "없음")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="저장된 상태 무시")
    ap.add_argument("--mock-vix", type=float)
    a = ap.parse_args()
    sys.exit(send_tests() if a.test else run(a))
