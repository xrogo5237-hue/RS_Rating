"""이어 채운 종목 목록 제외 검증 (저장소 변경 없음).
사용: python test_exclude_carried.py <RS_Rating_US.py 경로> [run_carry/run_detail.json] [run_carry/us_result.json]"""
import ast, sys, types, datetime as dt, json
import pandas as pd
path = sys.argv[1]
tree = ast.parse(open(path, encoding='utf-8').read())
keep = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.Import, ast.ImportFrom, ast.Assign))]
mod = types.ModuleType('us'); mod.__file__ = path
exec(compile(ast.Module(body=keep, type_ignores=[]), path, 'exec'), mod.__dict__)
res = []
def check(name, cond, detail=''):
    res.append(bool(cond)); print(('OK   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail else ''))

def rank_and_filter(results):
    df = pd.DataFrame(results)
    df['RS_Rating'] = (df['RS_Raw'].rank(pct=True) * 98 + 1).round().astype(int).clip(1, 99)
    return df, df.sort_values('RS_Raw', ascending=False).query('RS_Rating >= 80')

has = hasattr(mod, 'exclude_carried_from_output')
check('exclude_carried_from_output 함수 존재', has)

# 1 합성: 순위는 전체 모집단으로, 제외는 출력에서만
n = 1000
results = [{'Symbol': f'S{i}', 'Name': f'n{i}', 'RS_Raw': float(i)} for i in range(n)]
carried = ['S999', 'S850', 'S500', 'S10']   # 상위 2개는 RS>=80, 나머지 2개는 80 미만
df_all, top = rank_and_filter(results)
if has:
    kept, excl = mod.exclude_carried_from_output(top, [(s, '2026-12-16') for s in carried])
    check('합성: 제외된 것은 RS>=80 인 이어채움 종목 S999, S850', sorted(excl['Symbol']) == ['S850', 'S999'], str(sorted(excl['Symbol'])))
    check('합성: 출력에 이어채움 종목 없음', not set(kept['Symbol']) & set(carried))
    check('합성: 출력 행 수 = RS>=80 - 제외', len(kept) == len(top) - 2, f'{len(kept)} vs {len(top)}-2')
    m = kept.set_index('Symbol')['RS_Rating']
    ref = df_all.set_index('Symbol')['RS_Rating']
    check('합성: 남은 종목 RS_Rating = 이어채움 종목 포함 순위로 매긴 값', all(m[s] == ref[s] for s in m.index))
    # 순위에서 빼 버리면 값이 달라지는지 (모집단 유지가 의미 있는지) 확인용
    df_wo, _ = rank_and_filter([r for r in results if r['Symbol'] not in carried])
    k2, _ = mod.exclude_carried_from_output(top, [])
    check('합성: 이어채움 기록 없으면 그대로', len(k2) == len(top))
    k3, e3 = mod.exclude_carried_from_output(top.iloc[0:0], [('S1', 'x')])
    check('합성: 빈 결과도 처리', len(k3) == 0 and len(e3) == 0)

# 2 main() 안에서 순위 계산 -> 제외 -> 행 수 가드 순서인지 (소스 확인)
src = open(path, encoding='utf-8').read()
main_src = src[src.index('def main():'):]
i_rank = main_src.find("df_result['RS_Rating'] = df_result['RS_Raw'].rank")
i_excl = main_src.find('exclude_carried_from_output(df_result')
i_row = main_src.find('problems += row_guard(len(df_result), prev)')
i_save = main_src.find('df_result.to_json(')
check('main: 순위 계산 < 이어채움 제외 < 행 수 가드 < 저장 순서', -1 < i_rank < i_excl < i_row < i_save, f'{i_rank},{i_excl},{i_row},{i_save}')

# 3 실제 샌드박스 데이터(run_carry)로 재현
if len(sys.argv) > 3 and has:
    det = json.load(open(sys.argv[2])); carry_out = json.load(open(sys.argv[3]))
    allres = det['all_results']
    carried_syms = sorted({s for s, d, v, why in det['fill_log'] if 'blank_no_trade_carry' in why})
    check('run_carry: 이어채움 종목 130개', len(carried_syms) == 130, str(len(carried_syms)))
    df_all, top = rank_and_filter(allres)
    ref = {r['Symbol']: r for r in carry_out}
    check('run_carry: 재현한 RS>=80 = 614행, 샌드박스 출력과 종목 동일', len(top) == 614 and set(top['Symbol']) == set(ref), f'{len(top)}')
    check('run_carry: 재현한 RS_Rating = 샌드박스 출력', all(int(r.RS_Rating) == ref[r.Symbol]['RS_Rating'] and abs(r.RS_Raw - ref[r.Symbol]['RS_Raw']) < 1e-9 for r in top.itertuples()))
    kept, excl = mod.exclude_carried_from_output(top, [(s, '2026-12-16') for s in carried_syms])
    print('  제외 종목:', [(r.Symbol, int(r.RS_Rating), round(r.RS_Raw, 3)) for r in excl.itertuples()])
    check('run_carry: 제외 = TJGC, NCEW, RDAC, KELYB 4개', sorted(excl['Symbol']) == ['KELYB', 'NCEW', 'RDAC', 'TJGC'])
    check('run_carry: 최종 출력 610행', len(kept) == 610, str(len(kept)))
    check('run_carry: 남은 종목 RS_Rating·RS_Raw = 샌드박스 run_carry 값', all(int(r.RS_Rating) == ref[r.Symbol]['RS_Rating'] and abs(r.RS_Raw - ref[r.Symbol]['RS_Raw']) < 1e-9 for r in kept.itertuples()))
    check('run_carry: 행 수 가드 610 vs 직전 601 통과', not mod.row_guard(len(kept), 601))
    # 제외 후 행 수로 검사하는지: 제외 전 505, 제외 후 495 이면 차단되어야 함
    check('행 수 가드: 최종 495행은 절대 하한 500 미만 -> 차단', bool(mod.row_guard(495, 601)))

print(f'\n실패 {sum(1 for x in res if not x)} / {len(res)}')
