"""박세익 기준 점수 — 숫자로 계산할 수 있는 항목만 (screen.py 가 받은 일봉을 그대로 씀).

근거: 박세익 대표(체슬리투자자문) 유튜브·인터뷰·저서에서 정리한 4단 구조
  1단 시장 문지기 / 2단 탈락 조건 / 3단 기업 점수 100점 / 4단 매도 신호
이 파일이 계산하는 것 (숫자 항목, 최대 59점):
  B 이익 성장 14점 (C: 최근 분기 영업이익 전년 동기 대비 8, A: 3년 전 대비 6)
  C 영업이익률 20점 (수준 10, 기울기 10)
  E 시장의 확인 15점 (52주 신고가 6, 상대 강도 5, 5개월선 4)
  F 가격 10점 (자기 역사적 PER·PBR 범위 대비, PBR 10배 초과 0)
나머지 41점(A 경쟁 지위 25, D 산업 성장성 10, B 실적 추정치 6)과 탈락 조건,
시장 국면 판정은 예약 작업이 웹 조사로 채점한다.

박 대표가 숫자를 말하지 않은 칸은 "방향"만 본다. 다만 '정체'로 볼 폭과
역사적 범위의 경계는 시스템이 정한 값이라 아래 상수로 모아 둔다.

데이터
  분기 실적: 금융감독원 OpenDART (환경변수 DART_KEY, 무료 발급)
  PER·PBR 이력, 코스피 지수, 외국인 매매: KRX(pykrx, KRX_ID/KRX_PW)
어느 하나가 실패해도 나머지 항목은 계산해서 저장한다.
"""
from __future__ import annotations

import io
import json
import math
import os
import statistics
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "sekik")
SHARD_SIZE = 100
CACHE = os.path.expanduser(os.getenv("SEKIK_CACHE", "~/.sekik_cache"))
BUDGET_MIN = float(os.getenv("SEKIK_BUDGET_MIN", "45"))   # 이 시간이 지나면 받기를 멈추고 다음 실행에서 이어 받음
T0 = time.time()


def over_budget():
    return time.time() - T0 > BUDGET_MIN * 60


def log(*a):
    print(f"[박세익 {time.time()-T0:5.0f}s]", *a, flush=True)


def _load(name):
    try:
        with open(os.path.join(CACHE, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(name, obj):
    os.makedirs(CACHE, exist_ok=True)
    tmp = os.path.join(CACHE, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(CACHE, name))

# ---- 시스템이 정한 경계값 (박 대표가 숫자를 말하지 않은 곳) ----
FLAT_GROWTH_PCT = 3.0   # 영업이익 증감이 ±3% 안이면 '정체'
FLAT_OPM_PP = 0.5       # 영업이익률 변화가 ±0.5%p 안이면 '횡보'
NEWHIGH_RECENT = 20     # 최근 20거래일 안에 52주 신고가를 냈으면 '신고가 경신 중'
RS_DAYS = 60            # 상대 강도: 최근 60거래일 중 시장이 빠진 날
HIST_LOW, HIST_HIGH = 25, 75   # 역사적 PER·PBR 분위: 25% 아래 '낮음', 75% 위 '높음'
HIST_YEARS = 5

# ---- 박 대표가 직접 말한 숫자 ----
OPM_LEVELS = [(40, 10), (25, 8), (15, 5)]   # 이하는 2점
PBR_CAP = 10.0


# ================================================================ 공통
def _num(s):
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def direction(cur, prev, flat=FLAT_GROWTH_PCT):
    """증가/정체/감소 와 증감률(%). 적자 폭이 줄면 증가로 본다(박 대표)."""
    if cur is None or prev is None:
        return None, None
    if prev == 0:
        return ("증가" if cur > 0 else "감소" if cur < 0 else "정체"), None
    pct = (cur - prev) / abs(prev) * 100
    if abs(pct) <= flat:
        return "정체", round(pct, 1)
    return ("증가" if cur > prev else "감소"), round(pct, 1)


# ================================================================ DART 분기 실적
DART = "https://opendart.fss.or.kr/api"
REPRTS = [("11013", 1), ("11012", 2), ("11014", 3), ("11011", 4)]   # 1분기, 반기, 3분기, 사업보고서
REV_NAMES = ("매출액", "수익(매출액)", "영업수익", "매출")
OP_NAMES = ("영업이익", "영업이익(손실)")


def dart_corp_codes(key):
    r = requests.get(f"{DART}/corpCode.xml", params={"crtfc_key": key}, timeout=60)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    root = ET.fromstring(z.read(z.namelist()[0]))
    out = {}
    for el in root.iter("list"):
        sc = (el.findtext("stock_code") or "").strip()
        if sc:
            out[sc] = el.findtext("corp_code").strip()
    return out


def dart_multi(key, corp_codes, year, reprt):
    for attempt in range(3):
        try:
            r = requests.get(f"{DART}/fnlttMultiAcnt.json",
                             params={"crtfc_key": key, "corp_code": ",".join(corp_codes),
                                     "bsns_year": str(year), "reprt_code": reprt}, timeout=30)
            js = r.json()
            if js.get("status") == "000":
                return js.get("list", [])
            if js.get("status") == "013":   # 조회된 데이터 없음
                return []
            if js.get("status") == "020":   # 요청 한도 초과
                raise RuntimeError("DART 하루 요청 한도 초과")
            time.sleep(1 + attempt)
        except RuntimeError:
            raise
        except Exception:
            time.sleep(1 + attempt)
    return []


def pick_accounts(rows):
    """한 회사·한 보고서의 rows → {'rev': (당기, 누적), 'op': (당기, 누적)}. 연결(CFS) 우선."""
    by_fs = {}
    for r in rows:
        if r.get("sj_div") not in ("IS", "CIS"):
            continue
        nm = (r.get("account_nm") or "").replace(" ", "")
        kind = "op" if nm in OP_NAMES else "rev" if nm in REV_NAMES else None
        if not kind:
            continue
        by_fs.setdefault(r.get("fs_div", "OFS"), {}).setdefault(
            kind, (_num(r.get("thstrm_amount")), _num(r.get("thstrm_add_amount"))))
    for fs in ("CFS", "OFS"):
        if fs in by_fs and "op" in by_fs[fs]:
            return fs, by_fs[fs]
    return None, {}


def quarters_from_reports(reports):
    """reports: {(year, q): {'rev': (amt, add), 'op': (amt, add)}} → {(year,q): {'rev','op'}} 3개월 값.
    1분기·사업보고서의 당기금액은 누적(=1분기, =연간). 반기·3분기는 누적금액(add)이 있으면 그것을,
    없으면 당기금액을 3개월치로 보고 누적을 만든다."""
    out = {}
    years = sorted({y for y, _ in reports})
    for y in years:
        cum = {}
        for kind in ("rev", "op"):
            c = {}
            for q in (1, 2, 3, 4):
                rep = reports.get((y, q), {}).get(kind)
                if not rep:
                    continue
                amt, add = rep
                if q in (1, 4):
                    c[q] = amt
                elif add is not None:
                    c[q] = add
                elif amt is not None and c.get(q - 1) is not None:
                    c[q] = c[q - 1] + amt
            cum[kind] = c
        for q in (1, 2, 3, 4):
            vals = {}
            for kind in ("rev", "op"):
                c = cum[kind]
                if q == 1:
                    v = c.get(1)
                else:
                    v = c[q] - c[q - 1] if c.get(q) is not None and c.get(q - 1) is not None else None
                vals[kind] = v
            if vals["op"] is not None:
                out[(y, q)] = vals
    return out


DEADLINE = {1: (5, 20), 2: (8, 20), 3: (11, 20), 4: (4, 5)}   # 제출 기한(4분기=다음 해)
PERIOD_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}


def _final_after(y, q):
    m, d = DEADLINE[q]
    return date(y + 1 if q == 4 else y, m, d) + timedelta(days=21)


def fetch_quarters(key, codes, years):
    """codes: 종목코드 목록 → ({code: {(y,q): {'rev','op'}}}, {code: CFS/OFS}).
    받은 보고서는 캐시에 두고, 제출 기한이 3주 넘게 지난 보고서는 다시 받지 않는다."""
    today = datetime.now(KST).date()
    cache = _load("dart.json")          # {"y-q": {"fetched": "YYYY-MM-DD", "data": {code: [fs, acc]}}}
    cmap = dart_corp_codes(key)
    corp_of = {c: cmap[c] for c in codes if c in cmap}
    code_of = {v: k for k, v in corp_of.items()}
    corps = list(corp_of.values())
    calls, skipped = 0, 0
    for y in years:
        for reprt, q in REPRTS:
            k = f"{y}-{q}"
            pm, pd_ = PERIOD_END[q]
            if date(y, pm, pd_) >= today:
                continue                                    # 아직 끝나지 않은 분기
            ent = cache.get(k)
            if ent and ent.get("fetched", "") >= _final_after(y, q).isoformat():
                skipped += 1
                continue                                    # 확정된 보고서
            if over_budget():
                log(f"시간 한도로 {k} 이후는 다음 실행에서 받음")
                return _assemble(cache), True
            data = {}
            for i in range(0, len(corps), 100):
                rows = dart_multi(key, corps[i:i + 100], y, reprt)
                calls += 1
                per = {}
                for r in rows:
                    code = code_of.get(r.get("corp_code"))
                    if code:
                        per.setdefault(code, []).append(r)
                for code, rs in per.items():
                    fs, acc = pick_accounts(rs)
                    if acc:
                        data[code] = [fs, {kk: list(v) for kk, v in acc.items()}]
                time.sleep(0.12)
            cache[k] = {"fetched": today.isoformat(), "data": data}
            _save("dart.json", cache)
            log(f"DART {k}: {len(data)}개 기업 (누적 호출 {calls}회)")
    log(f"DART 완료: 호출 {calls}회, 확정이라 건너뛴 보고서 {skipped}개")
    return _assemble(cache), False


def _assemble(cache):
    picked, fs_of = {}, {}
    for k, ent in cache.items():
        y, q = map(int, k.split("-"))
        for code, (fs, acc) in ent.get("data", {}).items():
            picked.setdefault(code, {})[(y, q)] = {kk: tuple(v) for kk, v in acc.items()}
            fs_of.setdefault(code, fs)
    return {code: quarters_from_reports(reps) for code, reps in picked.items()}, fs_of


# ================================================================ 항목 B·C (실적)
def score_bc(qs):
    """qs: {(y,q): {'rev','op'}} → B, C 점수와 근거."""
    keys = sorted(qs)
    res = {"B": None, "C": None, "sell": {}}
    if not keys:
        return res
    last = keys[-1]
    y, q = last
    op_now = qs[last]["op"]
    # B-C: 최근 분기 vs 전년 같은 분기
    prev = qs.get((y - 1, q), {}).get("op")
    d1, p1 = direction(op_now, prev)
    pts1 = {"증가": 8, "정체": 4, "감소": 0}.get(d1)
    # B-A: 최근 4개 분기 합 vs 3년 전 같은 4개 분기 합
    def ttm(end):
        ey, eq = end
        ks = []
        for k in range(4):
            qq, yy = eq - k, ey
            while qq <= 0:
                qq += 4
                yy -= 1
            ks.append((yy, qq))
        vals = [qs.get(k, {}).get("op") for k in ks]
        return sum(vals) if all(v is not None for v in vals) else None
    t_now, t_3y = ttm(last), ttm((y - 3, q))
    d2, p2 = direction(t_now, t_3y)
    pts2 = {"증가": 6, "정체": 3, "감소": 0}.get(d2)
    res["B"] = {"quarter": f"{y}Q{q}",
                "c": {"dir": d1, "pct": p1, "op": op_now, "prevOp": prev, "pts": pts1},
                "a": {"dir": d2, "pct": p2, "ttm": t_now, "ttm3y": t_3y, "pts": pts2},
                "pts": (pts1 or 0) + (pts2 or 0), "max": 14}
    # C: 영업이익률 (최근 분기) 수준 + 최근 3개 분기 기울기
    opm = []
    for k in keys[-4:]:
        rev, op = qs[k]["rev"], qs[k]["op"]
        opm.append([f"{k[0]}Q{k[1]}", round(op / rev * 100, 1) if rev and rev > 0 else None])
    cur = opm[-1][1]
    if cur is None:
        res["C"] = {"opm": opm, "pts": None, "max": 20}
        return res
    lv = next((p for t, p in OPM_LEVELS if cur >= t), 2)
    vals = [v for _, v in opm[-3:] if v is not None]
    slope, sp = None, None
    if len(vals) >= 2:
        d_last = vals[-1] - vals[-2]
        d_prev = vals[-2] - vals[-3] if len(vals) >= 3 else None
        if d_last > FLAT_OPM_PP:
            slope, sp = "상승", 10
        elif d_last >= -FLAT_OPM_PP:
            slope, sp = "횡보", 5
        elif d_prev is not None and d_prev < -FLAT_OPM_PP:
            slope, sp = "2분기 연속 하락", 0
        else:
            slope, sp = "1분기 하락", 2
    res["C"] = {"opm": opm, "level": cur, "levelPts": lv, "slope": slope, "slopePts": sp,
                "pts": lv + (sp or 0), "max": 20}
    res["sell"]["opmDown2q"] = slope == "2분기 연속 하락"
    return res


# ================================================================ 항목 E (일봉)
def market_proxy(all_bars):
    """날짜별 전 종목 등락률 중앙값 = 시장 움직임."""
    by_date = {}
    for _, bars in all_bars.values():
        for a, b in zip(bars, bars[1:]):
            if a["close"] > 0 and b["volume"] > 0:
                by_date.setdefault(b["date"], []).append(b["close"] / a["close"] - 1)
    return {d: statistics.median(v) for d, v in by_date.items() if len(v) >= 200}


def monthly_closes(bars):
    out = {}
    for b in bars:
        out[b["date"][:7]] = b["close"]
    return [out[k] for k in sorted(out)]


def score_e(bars, mkt):
    if len(bars) < 30:
        return None
    last = bars[-1]
    # 52주 신고가: 최근 20거래일 안에 고가가 그 시점 직전 52주 최고가를 넘었나
    days_since = None
    for k in range(len(bars) - 1, max(0, len(bars) - NEWHIGH_RECENT) - 1, -1):
        d = datetime.strptime(bars[k]["date"], "%Y-%m-%d").date()
        cutoff = (d - timedelta(days=364)).isoformat()
        if bars[0]["date"] > cutoff:
            break
        prior = max((b["high"] for b in bars[:k] if b["date"] >= cutoff), default=None)
        if prior and bars[k]["high"] > prior:
            days_since = len(bars) - 1 - k
            break
    nh = 6 if days_since is not None else 0
    # 상대 강도: 시장이 빠진 날 평균 수익률이 시장보다 나은가
    rs_s, rs_m = [], []
    for a, b in zip(bars[-RS_DAYS - 1:], bars[-RS_DAYS:]):
        m = mkt.get(b["date"])
        if m is not None and m < 0 and a["close"] > 0:
            rs_s.append(b["close"] / a["close"] - 1)
            rs_m.append(m)
    rs = None
    if len(rs_s) >= 5:
        s_avg, m_avg = sum(rs_s) / len(rs_s) * 100, sum(rs_m) / len(rs_m) * 100
        rs = {"downDays": len(rs_s), "stockAvg": round(s_avg, 2), "marketAvg": round(m_avg, 2),
              "pts": 5 if s_avg > m_avg else 0}
    # 5개월 이동평균선: 최근 5개 월말 종가(이번 달은 현재가) 평균
    mc = monthly_closes(bars)
    ma5 = sum(mc[-5:]) / 5 if len(mc) >= 5 else None
    above = (last["close"] > ma5) if ma5 else None
    pts = nh + (rs["pts"] if rs else 0) + (4 if above else 0)
    return {"newHighDaysAgo": days_since, "newHighPts": nh, "rs": rs,
            "ma5m": round(ma5, 1) if ma5 else None, "aboveMa5m": above, "ma5mPts": 4 if above else 0,
            "pts": pts, "max": 15}


# ================================================================ 항목 F (KRX 밸류에이션 이력)
def krx_fundamental_history(years=HIST_YEARS):
    """월말 기준 PER·PBR → ({code: [(date, per, pbr), ...]}, 중단 여부). 지난 월말 값은 캐시."""
    from pykrx import stock
    today = datetime.now(KST).date()
    cache = _load("krx.json")           # {"YYYY-MM": {"date": d, "v": {code: [per, pbr]}}}
    want, stopped = [], False
    for m in range(years * 12, -1, -1):
        y, mo = today.year, today.month - m
        while mo <= 0:
            mo += 12
            y -= 1
        key = "now" if m == 0 else f"{y}-{mo:02d}"
        want.append(key)
        if key != "now" and key in cache:
            continue
        if over_budget():
            stopped = True
            break
        d = (date(y, mo, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if m == 0:
            d = today - timedelta(days=1)
        for _ in range(7):
            if d.weekday() < 5:
                try:
                    df = stock.get_market_fundamental(d.strftime("%Y%m%d"), market="ALL")
                except Exception:
                    df = None
                if df is not None and len(df) and "PBR" in df.columns and df["PBR"].sum() > 0:
                    cache[key] = {"date": d.isoformat(), "v": {c: [round(float(r.get("PER", 0) or 0), 2),
                                                                     round(float(r.get("PBR", 0) or 0), 2)]
                                                                 for c, r in df.iterrows()}}
                    break
            d -= timedelta(days=1)
        time.sleep(0.2)
    cache = {k: v for k, v in cache.items() if k in want}
    _save("krx.json", cache)
    hist = {}
    for key in want:
        ent = cache.get(key)
        if not ent:
            continue
        for c, (per, pbr) in ent["v"].items():
            hist.setdefault(c, []).append((ent["date"], per, pbr))
    log(f"KRX PER·PBR 이력 {sum(1 for k in want if k in cache)}/{len(want)}개월")
    return hist, stopped


def pctile(xs, v):
    xs = sorted(xs)
    return round(sum(1 for x in xs if x <= v) / len(xs) * 100) if xs else None


def score_f(series):
    """series: [(date, per, pbr), ...] 오래된 순. 현재 = 마지막."""
    if not series or len(series) < 12:
        return None
    series = [(d, p or 0, b or 0) for d, p, b in series]
    _, per, pbr = series[-1]
    if pbr <= 0:
        return None
    if pbr > PBR_CAP:
        return {"per": per, "pbr": pbr, "label": "PBR 10배 초과", "pts": 0, "max": 10, "pbrOver10": True}
    use_per = per > 0 and sum(1 for _, p, _ in series if p > 0) >= len(series) * 0.8
    xs = [p for _, p, _ in series if p > 0] if use_per else [b for _, _, b in series if b > 0]
    cur = per if use_per else pbr
    if not xs or not cur or cur <= 0:
        return None
    pc = pctile(xs, cur)
    label, pts = ("낮음", 10) if pc <= HIST_LOW else ("높음", 2) if pc > HIST_HIGH else ("범위 안", 6)
    return {"per": round(per, 2), "pbr": round(pbr, 2), "basis": "PER" if use_per else "PBR",
            "percentile": pc, "histMin": round(min(xs), 2), "histMax": round(max(xs), 2),
            "label": label, "pts": pts, "max": 10, "pbrOver10": False}


# ================================================================ 1단 시장 지표 (판정 재료)
def ema(xs, n):
    k, out, e = 2 / (n + 1), [], None
    for x in xs:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def market_indicators():
    from pykrx import stock
    from screen import rsi_series   # 같은 Wilder RSI
    today = datetime.now(KST).date()
    start = (today - timedelta(days=800)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    out = {}
    for name, ticker in (("KOSPI", "1001"), ("KOSDAQ", "2001")):
        try:
            df = stock.get_index_ohlcv(start, end, ticker)
            wk = {}
            for idx, row in df.iterrows():
                y, w, _ = idx.isocalendar()
                wk[(y, w)] = (idx.strftime("%Y-%m-%d"), float(row["종가"]))
            closes = [v[1] for _, v in sorted(wk.items())]
            rsi = rsi_series(closes)
            macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
            sig = ema(macd, 9)
            osc = [a - b for a, b in zip(macd, sig)]
            out[name] = {"close": closes[-1], "weekRsi": round(rsi[-1], 1) if rsi[-1] else None,
                         "weekRsiMin8w": round(min(r for r in rsi[-8:] if r is not None), 1),
                         "macdOsc": round(osc[-1], 2), "macdOscPrev": round(osc[-2], 2),
                         "ma5m": None}
            mc = {}
            for idx, row in df.iterrows():
                mc[idx.strftime("%Y-%m")] = float(row["종가"])
            m5 = [mc[k] for k in sorted(mc)][-5:]
            out[name]["ma5m"] = round(sum(m5) / 5, 1)
        except Exception as e:  # noqa
            out[name] = {"error": str(e)[:200]}
    try:
        s = (today - timedelta(days=60)).strftime("%Y%m%d")
        df = stock.get_market_trading_value_by_date(s, end, "KOSPI")
        col = [c for c in df.columns if "외국인" in c][0]
        v = df[col].tolist()
        out["foreignNetKOSPI"] = {"last5": int(sum(v[-5:])), "last20": int(sum(v[-20:])),
                                  "prev20": int(sum(v[-40:-20]))}
    except Exception as e:  # noqa
        out["foreignNetKOSPI"] = {"error": str(e)[:200]}
    return out


# ================================================================ 실행
def run(all_bars, source=""):
    """screen.py 가 받은 all_bars: {code: (meta, bars)} 로 전 종목 숫자 점수를 계산해 저장."""
    now = datetime.now(KST)
    notes = []
    codes = list(all_bars)

    qtrs, fs_of = {}, {}
    key = os.getenv("DART_KEY")
    if key:
        try:
            yrs = list(range(now.year - 4, now.year + 1))
            (qtrs, fs_of), cut = fetch_quarters(key, codes, yrs)
            if cut:
                notes.append("DART 실적을 일부만 받음: 다음 실행에서 이어 받음")
        except Exception as e:  # noqa
            notes.append(f"DART 실패: {str(e)[:200]}")
    else:
        notes.append("DART_KEY 없음: B·C 항목 계산 안 됨")

    hist = {}
    try:
        hist, cut = krx_fundamental_history()
        if cut:
            notes.append("PER·PBR 이력을 일부만 받음: 다음 실행에서 이어 받음")
    except Exception as e:  # noqa
        notes.append(f"KRX PER·PBR 이력 실패: {str(e)[:200]}")

    mkt = market_proxy(all_bars)
    stocks = {}
    bad = 0
    for code, (meta, bars) in all_bars.items():
      try:
        bars = sorted((b for b in bars if b["close"] > 0), key=lambda b: b["date"])
        bc = score_bc(qtrs.get(code, {}))
        e = score_e(bars, mkt)
        f = score_f(hist.get(code))
        parts = {"B": bc["B"], "C": bc["C"], "E": e, "F": f}
        got = sum(p["pts"] for p in parts.values() if p and p.get("pts") is not None)
        mx = sum(p["max"] for p in parts.values() if p and p.get("pts") is not None)
        sell = {**bc["sell"], "pbrOver10": bool(f and f.get("pbrOver10")),
                "below5m": (e["aboveMa5m"] is False) if e else None}
        q = qtrs.get(code, {})
        stocks[code] = {"code": code, "name": meta["name"], "market": meta.get("market"),
                        "close": bars[-1]["close"] if bars else None,
                        "date": bars[-1]["date"] if bars else None,
                        "fs": fs_of.get(code),
                        "quarters": [[f"{y}Q{qq}", q[(y, qq)]["rev"], q[(y, qq)]["op"]] for y, qq in sorted(q)[-8:]],
                        **parts, "numeric": got, "numericMax": mx, "sell": sell}
      except Exception as ex:  # noqa — 한 종목 오류로 전체가 멈추지 않게
        bad += 1
        if bad <= 5:
            print(f"종목 {code} 점수 오류: {ex!r}", file=sys.stderr, flush=True)
    if bad:
        notes.append(f"점수 계산 오류 {bad}종목은 제외됨")
    log(f"종목 점수 {len(stocks)}개")

    # 검증용 로그: 삼성전자
    s = stocks.get("005930")
    if s:
        print("검증 005930:", json.dumps({k: s[k] for k in ("quarters", "C", "F")}, ensure_ascii=False)[:800])

    market = {}
    try:
        market = market_indicators()
    except Exception as e:  # noqa
        notes.append(f"시장 지표 실패: {str(e)[:200]}")

    write(stocks, market, notes, source, now)
    return stocks


def write(stocks, market, notes, source, now):
    os.makedirs(OUT, exist_ok=True)
    for fn in os.listdir(OUT):
        if fn.startswith("shard_"):
            os.remove(os.path.join(OUT, fn))
    codes = sorted(stocks)
    shards = [codes[i:i + SHARD_SIZE] for i in range(0, len(codes), SHARD_SIZE)]
    gen = now.isoformat(timespec="seconds")
    index = {"generatedAt": gen, "source": source, "notes": notes, "shards": len(shards),
             "stocks": {}}
    for n, chunk in enumerate(shards):
        sid = f"{n:02d}"
        for c in chunk:
            index["stocks"][c] = [stocks[c]["name"], stocks[c]["market"], sid]
        with open(os.path.join(OUT, f"shard_{sid}.json"), "w", encoding="utf-8") as f:
            json.dump({"shard": sid, "generatedAt": gen, "stocks": {c: stocks[c] for c in chunk}},
                      f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT, "market.json"), "w", encoding="utf-8") as f:
        json.dump({"generatedAt": gen, **market}, f, ensure_ascii=False, indent=1)
    print(f"[박세익 점수] {len(stocks)}종목, 조각 {len(shards)}개, 메모: {notes}")
