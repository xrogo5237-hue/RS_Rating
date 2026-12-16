import FinanceDataReader as fdr
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, timezone
from tqdm import tqdm
import time
import warnings
warnings.filterwarnings('ignore')

LOOKBACK_DAYS = 400
MIN_DAYS = 252
OUTPUT_FILE = "kr_result.json"

# ---- 결과 행 수 보호 (제안) ----
MIN_ROWS_ABS = 480          # 결과(RS 80 이상) 행 수 절대 하한. 과거 정상본 최소 513
MIN_ROWS_RATIO = 0.90       # 직전 커밋본 대비 하한
PREV_HEALTHY_MIN = 480      # 직전 커밋본이 이 값 이상일 때만 비율 검사

def previous_row_count(path):
    try:
        with open(path, encoding='utf-8') as f:
            return len(json.load(f))
    except Exception:
        return None

def row_guard(new_count, prev_count, abs_min=MIN_ROWS_ABS, ratio=MIN_ROWS_RATIO, prev_healthy_min=PREV_HEALTHY_MIN):
    problems = []
    if new_count < abs_min:
        problems.append(f"결과 행 수 {new_count} < 절대 하한 {abs_min}")
    if prev_count is not None and prev_count >= prev_healthy_min and new_count < prev_count * ratio:
        problems.append(f"결과 행 수 {new_count} < 직전 커밋본 {prev_count} 의 {ratio:.0%} ({prev_count * ratio:.1f})")
    return problems

print("한국 종목 리스트를 가져오는 중...")

import os
import sys
import json
import requests

# ---- 종목 목록 로더: KRX 점검/캐시 404 등으로 fdr.StockListing이 실패해도 다음 소스로 대체 ----
# 순서: 1) fdr.StockListing(기존 방식)  2) fdr 캐시 CSV 직접 읽기(오늘~7일 전)
#       3) 네이버 모바일 API  4) 저장소의 마지막 정상 스냅샷
# 모든 소스가 실패하면 비정상 종료하며, 이 경우 kr_result.json은 쓰지 않는다(기존 파일 유지).
SNAPSHOT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kr_listing_snapshot.csv")
MIN_LIST = 2500     # 정상 약 2,770개
MAX_LIST = 3500
_CACHE_URL = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
              "refs/heads/master/data/listing/krx/{d}.csv")
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

def _norm_listing(df):
    df = df[['Code', 'Name']].rename(columns={'Code': 'Symbol'})
    df['Symbol'] = df['Symbol'].astype(str).str.strip().str.zfill(6)
    return df.drop_duplicates('Symbol').reset_index(drop=True)

def _from_fdr():
    kospi = fdr.StockListing('KOSPI')[['Code', 'Name']]
    kosdaq = fdr.StockListing('KOSDAQ')[['Code', 'Name']]
    out = pd.concat([kospi, kosdaq], ignore_index=True)
    return out.rename(columns={'Code': 'Symbol'}), "fdr_stocklisting"

def _from_fdr_cache():
    errs = []
    today = datetime.now(timezone(timedelta(hours=9))).date()
    for i in range(8):
        d = (today - timedelta(days=i)).isoformat()
        try:
            df = pd.read_csv(_CACHE_URL.format(d=d), dtype={'Code': str, 'MarketId': str})
            # KOSPI + KOSDAQ (KONEX 제외), fdr.StockListing과 같은 순서(KOSPI 먼저, KOSDAQ 다음)
            df = pd.concat([df[df['MarketId'] == 'STK'], df[df['MarketId'] == 'KSQ']], ignore_index=True)
            if len(df) < MIN_LIST:
                errs.append(f"{d}: {len(df)}개")
                continue
            return _norm_listing(df), f"fdr_cache_direct date={d}"
        except Exception as e:
            errs.append(f"{d}: {type(e).__name__}")
    raise RuntimeError("캐시 CSV 없음 (" + ", ".join(errs) + ")")

def _from_naver():
    rows = []
    for m in ('KOSPI', 'KOSDAQ'):
        p = 1
        while True:
            j = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{m}",
                             params={'page': p, 'pageSize': 100}, headers=_UA, timeout=30).json()
            st = j.get('stocks', [])
            if not st:
                break
            # 종목만(ETF/ETN 제외), 펀드성 'X클래스' 제외
            rows += [(s['itemCode'], s['stockName']) for s in st
                     if s.get('stockEndType') == 'stock' and not str(s['stockName']).endswith('클래스')]
            if p * 100 >= j.get('totalCount', 0):
                break
            p += 1
            time.sleep(0.05)
    return _norm_listing(pd.DataFrame(rows, columns=['Code', 'Name'])), "naver_mobile_api"

def _from_snapshot():
    df = pd.read_csv(SNAPSHOT_FILE, dtype={'Symbol': str}).rename(columns={'Symbol': 'Code'})
    return _norm_listing(df), "committed_snapshot"

def load_listing():
    errs = []
    for fn in (_from_fdr, _from_fdr_cache, _from_naver, _from_snapshot):
        name = fn.__name__.lstrip('_')
        try:
            df, src = fn()
            if not (MIN_LIST <= len(df) <= MAX_LIST):
                raise ValueError(f"종목 수 이상: {len(df)}개")
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:400]}".replace("\n", " ")
            errs.append(f"{name}: {msg}")
            print(f"[listing] 실패 source={name} -> {msg}")
            continue
        print(f"[listing] source={src} count={len(df)}")
        if fn is not _from_snapshot:
            try:
                df.sort_values('Symbol').to_csv(SNAPSHOT_FILE, index=False, lineterminator="\n")
            except Exception as e:
                print(f"[listing] 스냅샷 저장 실패: {e}")
        return df
    print("[listing] 모든 소스 실패 - kr_result.json을 갱신하지 않습니다")
    sys.exit(1)

kr_list = load_listing()

print(f"총 한국 종목 수: {len(kr_list)}개")

def calculate_rs_raw(symbol):
    try:
        end_date = datetime.today()
        start_date = end_date - timedelta(days=LOOKBACK_DAYS)
        
        df = fdr.DataReader(symbol, start_date, end_date)
        
        if df is None or len(df) < MIN_DAYS:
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
            return None
        
        rs_raw = 0.4 * p3 + 0.2 * p6 + 0.2 * p9 + 0.2 * p12
        return rs_raw
    
    except Exception:
        return None

print("\nRS 점수를 계산하는 중...")
results = []

for idx, row in tqdm(kr_list.iterrows(), total=len(kr_list)):
    symbol = row['Symbol']
    name = row['Name']
    
    rs_raw = calculate_rs_raw(symbol)
    
    if rs_raw is not None:
        results.append({
            'Symbol': symbol,
            'Name': name,
            'RS_Raw': rs_raw
        })
    
    time.sleep(0.03)

if len(results) == 0:
    print("오류: 계산된 종목이 없습니다. kr_result.json 을 덮어쓰지 않습니다 (기존 파일 유지).")
    sys.exit(1)
else:
    df_result = pd.DataFrame(results)
    
    df_result['RS_Rating'] = df_result['RS_Raw'].rank(pct=True) * 98 + 1
    df_result['RS_Rating'] = df_result['RS_Rating'].round().astype(int)
    df_result['RS_Rating'] = df_result['RS_Rating'].clip(1, 99)
    
    df_result = df_result.sort_values('RS_Raw', ascending=False)
    df_result = df_result[df_result['RS_Rating'] >= 80]
    
    KST = timezone(timedelta(hours=9))
    update_time = datetime.now(KST).strftime('%Y-%m-%d %H:%M')
    df_result['UpdateTime'] = update_time
    
    prev = previous_row_count(OUTPUT_FILE)
    problems = row_guard(len(df_result), prev)
    if problems:
        print(f"\n오류: 데이터 품질 검사 실패 - {OUTPUT_FILE} 을 덮어쓰지 않습니다 (기존 파일 유지, 직전 커밋본 {prev}행).")
        for p in problems:
            print("  - " + p)
        sys.exit(1)

    tmp_file = OUTPUT_FILE + ".tmp"
    df_result.to_json(tmp_file, orient='records', force_ascii=False)
    os.replace(tmp_file, OUTPUT_FILE)
    
    print(f"\n완료! 80점 이상 {len(df_result)}개 종목 저장됨 (직전 커밋본 {prev}행)")
    print(f"결과 파일: {OUTPUT_FILE}")
    print("\n상위 10개:")
    print(df_result.head(10).to_string(index=False))