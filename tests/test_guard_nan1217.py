"""가드 수정안 검증 (저장소 변경 없음). 사용: python tests/test_guard_nan1217.py <RS_Rating_US.py 경로>"""
import ast, sys, types, datetime as dt
import pandas as pd
path = sys.argv[1]
tree = ast.parse(open(path, encoding='utf-8').read())
keep = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.Import, ast.ImportFrom, ast.Assign))]
mod = types.ModuleType('us'); mod.__file__ = path
exec(compile(ast.Module(body=keep, type_ignores=[]), path, 'exec'), mod.__dict__)
import inspect
sig = inspect.signature(mod.date_guard)
new = 'computed' in sig.parameters
res = []
def check(name, cond, detail=''):
    res.append(bool(cond)); print(('OK   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail else ''))
def guard(dates, dropped, last_nan, expected, computed=None, carried=0):
    kw = {}
    if new: kw = dict(computed=computed, carried=carried)
    return mod.date_guard(dates, dropped, last_nan, expected, **kw)
D16, D15, D14 = dt.date(2026,12,16), dt.date(2026,12,15), dt.date(2026,12,14)
print('대상:', path, '| 수정안 시그니처' if new else '| 현재 코드')
# 1 오늘(12/17) 실제 사례: 계산 3081, 이전 날짜 56, last_nan 141 전부 보정 실패
check('12/17 실제: 빈 봉 141개 보정 실패, 이전 날짜 56/3081 -> 통과해야 함(수정안)', not guard([D16]*3025+[D15]*56, 141, 141, D16, 3081, 0))
# 1b 수정안 적용 후 실제 실행(carry): 계산 3082, 보정 실패 11, carried 130, 이전 날짜 0
check('12/17 carry 적용 후: 보정 실패 11, 이어채움 130, 이전 날짜 0/3082 -> 통과', not guard([D16]*3082, 11, 141, D16, 3082, 130))
# 2 12/12 형: 실제 종가 누락(빈 봉 아님) 대량, 보정 실패 -> 이전 날짜로 계산된 비율 상승
check('12/12 형: 실제 종가 누락으로 이전 날짜 계산 40% (보정 실패 1500/계산 3000) -> 차단', bool(guard([D16]*1800+[D15]*1200, 1500, 1600, D16, 3000, 0)))
check('12/12 형 약화: 이전 날짜 계산 3% (90/3000), 보정 실패 90 -> 차단', bool(guard([D16]*2910+[D15]*90, 90, 100, D16, 3000, 0)))
# 3 12/16 13:14 형: 대부분 전일 봉
check('12/16 형: 전부 전일 봉(12/15) -> 차단', bool(guard([D15]*3000, 0, 0, D16, 3000, 0)))
check('12/16 형: 대부분 전일 봉 + 보정 실패 다수 -> 차단', bool(guard([D16]*4+[D15]*3000, 3000, 4700, D16, 3004, 0)))
# 4 보정 실패가 계산 종목의 2% 초과 (이전 날짜 비율은 2% 이하로 숨은 경우)
check('보정 실패 70 / 계산 3000 = 2.3%, 이전 날짜 1% -> 차단', bool(guard([D16]*2970+[D15]*30, 70, 80, D16, 3000, 0)))
check('보정 실패 6 / 계산 3000, 이전 날짜 0.2% -> 통과(5개 초과지만 비율 작음)', not guard([D16]*2994+[D15]*6, 6, 10, D16, 3000, 0))
# 5 대량 빈 봉을 이어 채운 경우
check('빈 봉 이어채움 600 / 계산 3000 = 20% -> 차단', bool(guard([D16]*3000, 0, 600, D16, 3000, 600)))
check('빈 봉 이어채움 130 / 계산 3082 = 4.2% -> 통과', not guard([D16]*3082, 11, 141, D16, 3082, 130))
# 6 기존 정상
check('정상: NaN 없음 전부 기준일 -> 통과', not guard([D16]*3000, 0, 0, D16, 3000, 0))
check('정상: 이전 날짜 1% -> 통과', not guard([D16]*2970+[D15]*30, 0, 0, D16, 3000, 0))
# row guard 회귀
for new_n, prev, exp, lab in ((614,601,True,'614 vs 601'),(368,615,False,'12/12 368'),(24,601,False,'12/16 24'),(499,600,False,'499')):
    check(f'row_guard {lab}: 저장={not mod.row_guard(new_n, prev)} (기대 {exp})', (not mod.row_guard(new_n, prev)) is exp)
print(f'\n실패 {sum(1 for x in res if not x)} / {len(res)}')
