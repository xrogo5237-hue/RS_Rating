import FinanceDataReader as fdr
import pandas as pd
import numpy as np
import requests
from datetime import datetime, timedelta, timezone
from tqdm import tqdm
import time
import os
import sys
import json
import math
import urllib.request
import urllib.parse
import threading
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
import warnings
warnings.filterwarnings('ignore')

LOOKBACK_DAYS = 400
MIN_DAYS = 252
OUTPUT_FILE = "us_result.json"
MIN_PRICE = 5.0

# ---- 데이터 품질 보호 설정 (제안) ----
MIN_ROWS_ABS = 500          # 결과(RS 80 이상) 행 수 절대 하한. 과거 정상본 최소 587
MIN_ROWS_RATIO = 0.90       # 직전 커밋본 대비 하한
PREV_HEALTHY_MIN = 500      # 직전 커밋본이 이 값 이상일 때만 비율 검사 (이미 깨진 파일 기준으로 복구를 막지 않기 위해)
MAX_REF_MISMATCH_FRAC = 0.02  # 마지막 봉 날짜가 기준 세션과 다른(이전 날짜) 계산 종목 비율 상한
MAX_LAST_NAN_FRAC = 0.02   # 마지막 봉 Close 가 NaN 이었던 종목 중 보정 실패(직전 봉으로 계산) 비율 상한
MAX_DROP_COMPUTED_FRAC = 0.02  # 보정 실패 종목 수 / 계산 성공 종목 수 상한 (분모를 '빈 종목 수'가 아니라 '계산 종목 수'로)
MAX_BLANK_CARRY_FRAC = 0.10    # 거래 없는 빈 봉을 직전 종가로 이어 채운 종목 / 계산 성공 종목 수 상한 (대량 빈 봉 사고 방지)
FALLBACK_TOL = 0.01         # 두 대체 소스 종가 허용 차이($)
HTTP_TIMEOUT = 20
WORKERS = 4                 # 동시 처리 스레드 수 (환경변수 RS_WORKERS 로 변경 가능)
ET = ZoneInfo('America/New_York')
KST = timezone(timedelta(hours=9))
_UA = {'User-Agent': 'Mozilla/5.0'}

stats = {
    'list': 0, 'computed': 0,
    'skip_fetch_error': 0, 'skip_none_or_empty': 0, 'skip_short': 0, 'skip_price': 0,
    'skip_roc_nan': 0, 'skip_no_valid_close': 0, 'skip_proc_error': 0,
    'last_nan': 0, 'last_blank': 0, 'last_nan_filled': 0, 'last_nan_dropped': 0,
    'fill_fail_reasons': {}, 'skip_error_types': {},
}
_lock = threading.RLock()
fill_log = []      # (symbol, date, value, yahoo_meta, second)
drop_log = []      # (symbol, date, reason)
blank_carry_log = []  # 거래 없는 빈 봉을 직전 종가로 채운 (symbol, date)
last_dates = []    # 계산에 실제 사용된 마지막 봉 날짜


_local = threading.local()

def _session():
    # 스레드마다 연결을 재사용하는 세션 (TCP/TLS 재연결 비용 절감)
    if not hasattr(_local, 's'):
        _local.s = requests.Session()
    return _local.s

def _get_json(url, headers=None, attempts=3):
    """일시적 지연·끊김(ReadTimeout 등)에 대비해 최대 attempts 회 시도."""
    last = None
    for i in range(attempts):
        try:
            r = _session().get(url, headers=headers or _UA, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            if i < attempts - 1:
                time.sleep(1.5 * (i + 1))
    raise last


def _num(x):
    if x is None:
        return None
    try:
        v = float(str(x).replace('$', '').replace(',', ''))
    except ValueError:
        return None
    return None if math.isnan(v) else v


def yahoo_meta_close(symbol):
    """Yahoo chart API meta: (regularMarketPrice, 미국 동부 기준 날짜, 정규장 종료 이후인지)."""
    y = urllib.parse.quote(str(symbol).replace('.', '-').replace('/', '-').replace(' ', '-'))
    d = _get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{y}?range=5d&interval=1d")['chart']['result'][0]
    m = d.get('meta', {})
    p = _num(m.get('regularMarketPrice'))
    t = m.get('regularMarketTime')
    if p is None or not t:
        return None, None, False
    tt = datetime.fromtimestamp(t, ET)
    close_hm = nyse_session_close(tt.date()) or (16, 0)   # 조기 폐장일은 13:00 ET
    after_close = (tt.hour, tt.minute) >= close_hm
    return p, tt.date(), after_close


def nasdaq_close(symbol, day, assetclass='stocks'):
    """Nasdaq historical API 에서 day(date)의 종가. 없으면 None."""
    s = urllib.parse.quote(str(symbol).replace(' ', '.').replace('/', '.').replace('-', '.'))
    frm = (day - timedelta(days=10)).isoformat()
    to = (day + timedelta(days=1)).isoformat()
    url = f"https://api.nasdaq.com/api/quote/{s}/historical?assetclass={assetclass}&fromdate={frm}&todate={to}&limit=20"
    d = _get_json(url, {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    rows = (((d.get('data') or {}).get('tradesTable') or {}).get('rows')) or []
    for r in rows:
        try:
            rd = datetime.strptime(r['date'], '%m/%d/%Y').date()
        except Exception:
            continue
        if rd == day:
            return _num(r.get('close'))
    return None


def fred_sp500_close(day):
    # urllib 은 FRED 응답이 멈추는 경우가 있어(테스트 중 확인) requests 로 받는다.
    last = None
    for _ in range(3):
        try:
            r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500", headers=_UA, timeout=30)
            r.raise_for_status()
            for line in r.text.strip().splitlines():
                parts = line.split(',')
                if parts and parts[0] == day.isoformat():
                    return _num(parts[1]) if len(parts) > 1 else None
            return None
        except Exception as e:
            last = e
            time.sleep(3)
    raise last


def _after_session_close_now(day):
    """현재 시각(ET)이 day 의 정규장 마감 이후인지."""
    now_et = datetime.now(timezone.utc).astimezone(ET)
    if now_et.date() > day:
        return True
    if now_et.date() < day:
        return False
    close_hm = nyse_session_close(day) or (16, 0)
    return (now_et.hour, now_et.minute) >= close_hm


def verified_close(symbol, day, kind='stock', blank=False, prev_close=None):
    """마지막 봉(day)의 종가를 두 독립 값으로 교차 검증해 돌려준다.
    종목 : Yahoo chart meta.regularMarketPrice  vs  Nasdaq historical 종가
    지수 : Yahoo chart meta.regularMarketPrice  vs  FRED SP500(^GSPC) / Nasdaq COMP(^IXIC)
    기본 조건 : 두 값 모두 존재, meta 날짜 = day, 차이 <= $0.01,
               meta 시각이 그날 정규장 마감 이후 (단, meta 시각이 마감 전이어도 '현재'가 마감 이후면
               장 마감 뒤 마지막 체결가를 뜻하므로 허용).
    빈 봉(blank: O/H/L/V/Close 가 모두 NaN, 그날 거래 없음)일 때 추가 허용 :
       meta 날짜가 day 보다 이전이어도, Nasdaq 의 day 종가가 meta 값 또는 직전 봉 종가와 $0.01 이내로 같으면
       Nasdaq 의 day 종가를 쓴다 (거래 없는 날의 종가 = 직전 종가).
    반환 : (close or None, 사유)
    """
    if kind == 'stock':
        second = lambda: nasdaq_close(symbol, day, 'stocks')
        src = 'nasdaq'
    elif symbol == '^GSPC':
        second = lambda: fred_sp500_close(day)
        src = 'fred_sp500'
    elif symbol == '^IXIC':
        second = lambda: nasdaq_close('COMP', day, 'index')
        src = 'nasdaq_comp'
    else:
        return None, 'no_second_source_for_index'

    # 두 소스를 동시에 요청 (판정 규칙은 순차 요청과 동일)
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_meta = ex.submit(yahoo_meta_close, symbol)
        f_second = ex.submit(second)
        try:
            p, pdate, after_close = f_meta.result()
            meta_err = None
        except Exception as e:
            p, pdate, after_close, meta_err = None, None, False, e
        try:
            q = f_second.result()
            second_err = None
        except Exception as e:
            q, second_err = None, e
    if meta_err is not None:
        return None, f'yahoo_meta_error:{type(meta_err).__name__}'
    if p is None:
        return None, 'yahoo_meta_missing'
    if second_err is not None:
        return None, f'second_source_error:{type(second_err).__name__}'
    if q is None:
        return None, f'{src}_missing'

    if pdate == day:
        if not after_close and not _after_session_close_now(day):
            return None, 'yahoo_meta_before_close'
        if abs(p - q) > FALLBACK_TOL + 1e-9:
            return None, f'disagree(yahoo_meta={p}, {src}={q})'
        return p, f'ok({src}={q})'

    if blank and pdate is not None and pdate < day:
        if abs(p - q) <= FALLBACK_TOL + 1e-9:
            return q, f'ok_blank_carry(meta={p}@{pdate}, {src}={q})'
        if prev_close is not None and abs(prev_close - q) <= FALLBACK_TOL + 1e-9:
            return q, f'ok_blank_carry(prev_close={prev_close}, {src}={q})'
        return None, f'blank_disagree(meta={p}@{pdate}, prev_close={prev_close}, {src}={q})'
    return None, f'yahoo_meta_date_mismatch({pdate})'


def nasdaq_latest_before(symbol, day, assetclass='stocks'):
    """Nasdaq historical 에서 day 보다 이전의 가장 최근 행 (종가, 날짜). 없으면 (None, None)."""
    s = urllib.parse.quote(str(symbol).replace(' ', '.').replace('/', '.').replace('-', '.'))
    frm = (day - timedelta(days=10)).isoformat()
    url = f"https://api.nasdaq.com/api/quote/{s}/historical?assetclass={assetclass}&fromdate={frm}&todate={day.isoformat()}&limit=20"
    d = _get_json(url, {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    rows = (((d.get('data') or {}).get('tradesTable') or {}).get('rows')) or []
    best = (None, None)
    for r in rows:
        try:
            rd = datetime.strptime(r['date'], '%m/%d/%Y').date()
        except Exception:
            continue
        if rd < day and (best[1] is None or rd > best[1]):
            c = _num(r.get('close'))
            if c is not None:
                best = (c, rd)
    return best


def repair_last_close(df, symbol, kind='stock'):
    """마지막 봉 Close 가 NaN 이면 검증된 대체 종가로 채우고, 실패하면 그 봉을 버린다(NaN 은 절대 사용하지 않음).
    반환: (df, 상태)  상태: 'ok' | 'filled' | 'dropped'
    """
    if df is None or len(df) == 0 or 'Close' not in df.columns:
        return df, 'ok'
    if not pd.isna(df['Close'].iloc[-1]):
        return df, 'ok'
    last = df.iloc[-1]
    blank = all((c not in df.columns) or pd.isna(last[c]) for c in ['Open', 'High', 'Low', 'Volume'])
    prev_close = None
    if len(df) >= 2 and not pd.isna(df['Close'].iloc[-2]):
        prev_close = float(df['Close'].iloc[-2])
    with _lock:
        stats['last_nan'] += 1
        if blank:
            stats['last_blank'] += 1
    day = pd.Timestamp(df.index[-1]).date()
    val, why = verified_close(symbol, day, kind, blank=blank, prev_close=prev_close)
    if val is not None:
        df = df.copy()
        df.iloc[-1, df.columns.get_loc('Close')] = float(val)
        if 'Adj Close' in df.columns and pd.isna(df['Adj Close'].iloc[-1]):
            df.iloc[-1, df.columns.get_loc('Adj Close')] = float(val)
        with _lock:
            stats['last_nan_filled'] += 1
        with _lock:
            fill_log.append((symbol, day.isoformat(), float(val), why))
        return df, 'filled'
    # 거래 없는 빈 봉: Nasdaq 에 해당일 행이 없고, Nasdaq 의 최근 행이 직전 봉 날짜이며 그 종가가 직전 봉 종가와 같으면
    # 그날 종가 = 직전 종가 로 보고 채운다 (날짜는 해당일 그대로 유지).
    if blank and prev_close is not None and why.split('(')[0] == 'nasdaq_missing':
        try:
            lq, ld = nasdaq_latest_before(symbol, day)
        except Exception:
            lq, ld = None, None
        prev_day = pd.Timestamp(df.index[-2]).date() if len(df) >= 2 else None
        if lq is not None and ld == prev_day and abs(lq - prev_close) <= FALLBACK_TOL + 1e-9:
            df = df.copy()
            df.iloc[-1, df.columns.get_loc('Close')] = float(prev_close)
            if 'Adj Close' in df.columns and pd.isna(df['Adj Close'].iloc[-1]):
                df.iloc[-1, df.columns.get_loc('Adj Close')] = float(prev_close)
            with _lock:
                stats['last_nan_filled'] += 1
                stats['blank_carried'] = stats.get('blank_carried', 0) + 1
                blank_carry_log.append((symbol, day.isoformat()))
                fill_log.append((symbol, day.isoformat(), float(prev_close), f'blank_no_trade_carry(nasdaq_latest={lq}@{ld})'))
            return df, 'carried'
    with _lock:
        stats['last_nan_dropped'] += 1
    with _lock:
        stats['fill_fail_reasons'][why.split('(')[0]] = stats['fill_fail_reasons'].get(why.split('(')[0], 0) + 1
    with _lock:
        drop_log.append((symbol, day.isoformat(), why))
    # 끝부분의 Close NaN 봉을 모두 제거
    n = len(df)
    while n > 0 and pd.isna(df['Close'].iloc[n - 1]):
        n -= 1
    return df.iloc[:n], 'dropped'


def _is_http_404(exc):
    resp = getattr(exc, 'response', None)
    return resp is not None and getattr(resp, 'status_code', None) == 404


def calculate_rs_raw(symbol):
    try:
        end_date = datetime.today()
        start_date = end_date - timedelta(days=LOOKBACK_DAYS)

        try:
            df = fdr.DataReader(symbol, start_date, end_date)
        except Exception as e:
            with _lock:
                stats['skip_fetch_error'] += 1
            k = 'HTTP404' if _is_http_404(e) else type(e).__name__
            with _lock:
                stats['skip_error_types'][k] = stats['skip_error_types'].get(k, 0) + 1
            return None

        if df is None or len(df) == 0:
            with _lock:
                stats['skip_none_or_empty'] += 1
            return None

        df, _ = repair_last_close(df, symbol, 'stock')
        if len(df) == 0:
            with _lock:
                stats['skip_no_valid_close'] += 1
            return None

        if len(df) < MIN_DAYS:
            with _lock:
                stats['skip_short'] += 1
            return None

        if df['Close'].iloc[-1] < MIN_PRICE:
            with _lock:
                stats['skip_price'] += 1
            return None

        close = df['Close']

        def roc(days):
            if len(close) > days:
                return (close.iloc[-1] / close.iloc[-days-1] - 1) * 100
            return np.nan

        p3  = roc(63)
        p6  = roc(126)
        p9  = roc(189)
        p12 = roc(252)

        if any(pd.isna([p3, p6, p9, p12])):
            with _lock:
                stats['skip_roc_nan'] += 1
            return None

        rs_raw = 0.4 * p3 + 0.2 * p6 + 0.2 * p9 + 0.2 * p12
        with _lock:
            last_dates.append(pd.Timestamp(df.index[-1]).date())
        with _lock:
            stats['computed'] += 1
        return rs_raw

    except Exception:
        with _lock:
            stats['skip_proc_error'] += 1
        return None


def check_benchmark_indices():
    """참고용: 기준 지수(^GSPC, ^IXIC)의 마지막 봉 Close NaN 여부를 같은 방식으로 점검·보정 시도하고 로그만 남긴다.
    (RS_Rating_US.py 의 RS 계산은 지수를 쓰지 않으므로 결과에는 영향 없음)"""
    end_date = datetime.today()
    start_date = end_date - timedelta(days=LOOKBACK_DAYS)
    for idx in ('^GSPC', '^IXIC'):
        try:
            df = fdr.DataReader(idx, start_date, end_date)
            day = pd.Timestamp(df.index[-1]).date()
            if pd.isna(df['Close'].iloc[-1]):
                val, why = verified_close(idx, day, 'index')
                if val is not None:
                    print(f"[index] {idx} {day} Close=NaN -> 검증된 대체 종가 {val} 로 보정 가능 ({why})")
                else:
                    print(f"[index] {idx} {day} Close=NaN -> 보정 불가 ({why}), 해당 봉 제외 필요")
            else:
                print(f"[index] {idx} {day} Close={df['Close'].iloc[-1]:.2f} 정상")
        except Exception as e:
            print(f"[index] {idx} 점검 실패: {type(e).__name__}")


def previous_row_count(path):
    try:
        with open(path, encoding='utf-8') as f:
            return len(json.load(f))
    except Exception:
        return None


def row_guard(new_count, prev_count, abs_min=MIN_ROWS_ABS, ratio=MIN_ROWS_RATIO, prev_healthy_min=PREV_HEALTHY_MIN):
    """저장해도 되는지 판단. 반환: 문제 목록(비어 있으면 통과)."""
    problems = []
    if new_count < abs_min:
        problems.append(f"결과 행 수 {new_count} < 절대 하한 {abs_min}")
    if prev_count is not None and prev_count >= prev_healthy_min and new_count < prev_count * ratio:
        problems.append(f"결과 행 수 {new_count} < 직전 커밋본 {prev_count} 의 {ratio:.0%} ({prev_count * ratio:.1f})")
    return problems


# NYSE 휴장일 (pandas_market_calendars 를 쓸 수 없을 때의 예비 목록).
# 주의: 2026~2027 만 들어 있음. 2028 년 이후에는 아래 목록을 갱신하거나 pandas_market_calendars 설치가 필요.
NYSE_HOLIDAYS_FALLBACK = {
    '2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25',
    '2026-06-19', '2026-07-03', '2026-09-07', '2026-11-26', '2026-12-25',
    '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31',
    '2027-06-18', '2027-07-05', '2027-09-06', '2027-11-25', '2027-12-24',
}
# NYSE 조기 폐장일(13:00 ET 마감)
NYSE_EARLY_CLOSE_FALLBACK = {'2026-11-27', '2026-12-24', '2027-11-26'}
FALLBACK_LIST_LAST_YEAR = 2027

_cal_cache = {}


def _nyse_calendar():
    if 'cal' not in _cal_cache:
        try:
            import pandas_market_calendars as mcal
            _cal_cache['cal'] = mcal.get_calendar('NYSE')
        except Exception as e:
            print(f"[calendar] pandas_market_calendars 사용 불가({type(e).__name__}) -> 내장 휴장일 목록(2026~2027) 사용")
            _cal_cache['cal'] = None
    return _cal_cache['cal']


def nyse_session_close(day):
    """day 가 NYSE 거래일이면 정규장 마감 시각(ET, (시, 분)), 휴장일이면 None."""
    cal = _nyse_calendar()
    if cal is not None:
        try:
            sch = cal.schedule(start_date=day.isoformat(), end_date=day.isoformat())
            if len(sch) == 0:
                return None
            c = sch['market_close'].iloc[0].tz_convert(ET)
            return (c.hour, c.minute)
        except Exception as e:
            print(f"[calendar] 일정 조회 실패({type(e).__name__}) -> 내장 목록 사용")
    if day.weekday() >= 5 or day.isoformat() in NYSE_HOLIDAYS_FALLBACK:
        return None
    if day.year > FALLBACK_LIST_LAST_YEAR:
        print(f"[calendar] 경고: {day.year} 년 휴장일 목록이 내장되어 있지 않음 - 평일 여부만으로 판단")
    return (13, 0) if day.isoformat() in NYSE_EARLY_CLOSE_FALLBACK else (16, 0)


def expected_session(now_utc=None):
    """달력 기준 최근 마감 세션(미국 동부). 주말과 NYSE 휴장일을 건너뛴다.
    오늘은 마감 시각(보통 16:00 ET, 조기 폐장일 13:00 ET) 이후일 때만 포함."""
    now_et = (now_utc or datetime.now(timezone.utc)).astimezone(ET)
    d = now_et.date()
    close_hm = nyse_session_close(d)
    if close_hm is not None and (now_et.hour, now_et.minute) >= close_hm:
        return d
    d -= timedelta(days=1)
    while nyse_session_close(d) is None:
        d -= timedelta(days=1)
    return d


def date_guard(dates, dropped, last_nan, expected=None, computed=None, carried=0):
    """계산에 쓰인 마지막 봉 날짜가 기준 세션보다 이전인 종목이 많으면 문제.
    기준 세션 = max(마지막 봉 날짜의 최빈값, 달력상 최근 마감 세션).
    최빈값만 쓰면 대부분 종목이 전일 봉으로 계산된 경우(최빈값=전일)를 놓치므로 달력 기준을 함께 본다."""
    problems = []
    if dates:
        mode = pd.Series(dates).mode().iloc[0]
        exp = expected or expected_session()
        ref = max(mode, exp)
        stale = sum(1 for d in dates if d < ref)
        frac = stale / len(dates)
        print(f"기준 세션 {ref} (최빈 날짜 {mode}, 달력 기준 {exp}): 이전 날짜로 계산된 종목 {stale}/{len(dates)} ({frac:.1%})")
        if frac > MAX_REF_MISMATCH_FRAC:
            problems.append(f"기준 세션 {ref} 보다 이전 날짜로 계산된 종목 비율 {frac:.1%} > {MAX_REF_MISMATCH_FRAC:.0%}")
    n = computed if computed else len(dates)
    if n and dropped > 5 and dropped / n > MAX_DROP_COMPUTED_FRAC:
        problems.append(f"마지막 봉 Close NaN 보정 실패 {dropped}개 / 계산 성공 {n}개 = {dropped / n:.1%} > {MAX_DROP_COMPUTED_FRAC:.0%}")
    if n and carried > 5 and carried / n > MAX_BLANK_CARRY_FRAC:
        problems.append(f"거래 없는 빈 봉을 직전 종가로 채운 종목 {carried}개 / 계산 성공 {n}개 = {carried / n:.1%} > {MAX_BLANK_CARRY_FRAC:.0%}")
    return problems


def exclude_carried_from_output(df_top, carry_log):
    """거래 없는 빈 봉을 직전 종가로 이어 채운 종목을 최종 저장 목록에서만 제외한다.
    RS_Rating(백분위)은 이 함수 호출 전에 이어 채운 종목을 포함한 전체 계산 종목으로 이미 매겨져 있으므로,
    나머지 종목의 RS 값은 이어 채운 종목을 순위에 포함한 값 그대로 유지된다.
    df_top: RS 80 이상으로 거른 결과. carry_log: blank_carry_log [(symbol, date), ...].
    반환: (저장할 결과, 제외된 행)"""
    carried = {s for s, _ in carry_log}
    if len(df_top) == 0 or not carried:
        return df_top, df_top.iloc[0:0]
    mask = df_top['Symbol'].isin(carried)
    return df_top[~mask], df_top[mask]


def main():
    print("미국 종목 리스트를 가져오는 중...")

    nasdaq = fdr.StockListing('NASDAQ')
    nyse = fdr.StockListing('NYSE')
    us_list = pd.concat([nasdaq, nyse], ignore_index=True)

    exclude_keywords = [
        'ETF', 'Fund', 'Trust', 'Index', 'Income', 'Bond', 'Preferred',
        'Warrant', 'Unit', 'Notes', 'Debenture', 'Senior', 'Subordinated',
        'Due 20', 'Due 19', 'Due 18', '%', 'Coupon', 'ADR', 'Depositary'
    ]

    pattern = '|'.join(exclude_keywords)
    is_excluded = us_list['Name'].str.contains(pattern, case=False, na=False)
    us_list = us_list[is_excluded == False]
    us_list = us_list[['Symbol', 'Name']].reset_index(drop=True)

    print(f"필터 후 미국 종목 수: {len(us_list)}개")
    stats['list'] = len(us_list)

    check_benchmark_indices()

    print("\nRS 점수를 계산하는 중...")
    results = []

    limit = int(os.environ.get('RS_LIMIT', '0') or 0)  # 테스트용: 앞에서 N개만
    todo = us_list.head(limit) if limit > 0 else us_list

    # 종목별 조회를 적은 수의 스레드로 동시에 처리 (결과는 목록 순서대로 모아 기존과 같은 순서 유지)
    workers = max(1, int(os.environ.get('RS_WORKERS', str(WORKERS)) or WORKERS))
    print(f"동시 처리 스레드 수: {workers}")
    pairs = [(row['Symbol'], row['Name']) for _, row in todo.iterrows()]

    def _one(pair):
        symbol, name = pair
        rs_raw = calculate_rs_raw(symbol)
        time.sleep(0.05)
        return symbol, name, rs_raw

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for symbol, name, rs_raw in tqdm(ex.map(_one, pairs), total=len(pairs)):
            if rs_raw is not None:
                results.append({
                    'Symbol': symbol,
                    'Name': name,
                    'RS_Raw': rs_raw
                })

    # ---- 요약 로그 ----
    skipped = stats['list'] if not limit else len(todo)
    skipped -= stats['computed']
    print("\n===== US 데이터 품질 요약 =====")
    print(f"목록 {stats['list']}개 (계산 대상 {len(todo)}개) / 계산 성공 {stats['computed']}개 / 제외·실패 {skipped}개")
    print("제외·실패 사유: "
          f"조회 예외 {stats['skip_fetch_error']} {dict(sorted(stats['skip_error_types'].items(), key=lambda x: -x[1]))}, "
          f"None/빈 데이터 {stats['skip_none_or_empty']}, 252일 미만 {stats['skip_short']}, "
          f"종가 ${MIN_PRICE} 미만 {stats['skip_price']}, 수익률 NaN {stats['skip_roc_nan']}, "
          f"유효 종가 없음 {stats['skip_no_valid_close']}, 처리 오류 {stats['skip_proc_error']}")
    print(f"마지막 봉 Close NaN: {stats['last_nan']}개 (그중 O/H/L/V 도 모두 NaN 인 빈 봉 {stats['last_blank']}개) -> 대체 종가로 보정 {stats['last_nan_filled']}개, "
          f"보정 실패로 해당 봉 제외 {stats['last_nan_dropped']}개 {stats['fill_fail_reasons'] or ''}")
    for s, d, v, why in fill_log[:10]:
        print(f"  [보정] {s} {d} Close={v} {why}")
    if len(fill_log) > 10:
        print(f"  ... 보정 {len(fill_log)}개 중 10개만 표시")
    for s, d, why in drop_log[:30]:
        print(f"  [제외] {s} {d} 마지막 봉 NaN, 보정 실패: {why}")

    problems = []
    if len(results) == 0:
        problems.append("계산된 종목이 없습니다.")
        df_result = pd.DataFrame(columns=['Symbol', 'Name', 'RS_Raw'])
    else:
        df_result = pd.DataFrame(results)

        df_result['RS_Rating'] = df_result['RS_Raw'].rank(pct=True) * 98 + 1
        df_result['RS_Rating'] = df_result['RS_Rating'].round().astype(int)
        df_result['RS_Rating'] = df_result['RS_Rating'].clip(1, 99)

        df_result = df_result.sort_values('RS_Raw', ascending=False)
        df_result = df_result[df_result['RS_Rating'] >= 80]

        df_result, excluded_carried = exclude_carried_from_output(df_result, blank_carry_log)
        print(f"\n거래 없는 빈 봉 이어 채움 {len({s for s, _ in blank_carry_log})}개 (순위 계산에는 포함) -> RS 80 이상 저장 목록에서 제외 {len(excluded_carried)}개, 제외 후 {len(df_result)}개")
        for _, r in excluded_carried.iterrows():
            print(f"  [목록 제외] {r['Symbol']} {r['Name']} RS_Rating={int(r['RS_Rating'])} RS_Raw={r['RS_Raw']:.3f} (거래 없는 빈 봉, 직전 종가로 이어 채움)")

    if limit > 0:
        print(f"[테스트] RS_LIMIT={limit}: 표본 실행이므로 저장하지 않습니다. 80점 이상 {len(df_result)}개")
        return 0

    prev = previous_row_count(OUTPUT_FILE)
    problems += row_guard(len(df_result), prev)
    problems += date_guard(last_dates, stats['last_nan_dropped'], stats['last_nan'], computed=stats['computed'], carried=stats.get('blank_carried', 0))

    if problems:
        print(f"\n오류: 데이터 품질 검사 실패 - {OUTPUT_FILE} 을 덮어쓰지 않습니다 (기존 파일 유지, 직전 커밋본 {prev}행).")
        for p in problems:
            print("  - " + p)
        return 1

    update_time = datetime.now(KST).strftime('%Y-%m-%d %H:%M')
    df_result['UpdateTime'] = update_time

    tmp_file = OUTPUT_FILE + ".tmp"
    df_result.to_json(tmp_file, orient='records', force_ascii=False)
    os.replace(tmp_file, OUTPUT_FILE)

    print(f"\n완료! 80점 이상 {len(df_result)}개 종목 저장됨 (직전 커밋본 {prev}행)")
    print(f"결과 파일: {OUTPUT_FILE}")
    print("\n상위 10개:")
    print(df_result.head(10).to_string(index=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
