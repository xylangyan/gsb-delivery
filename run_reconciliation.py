"""End-to-end reconciliation demo on synthetic local 835 remittances.

Run: python run_reconciliation.py
"""

from decimal import Decimal

import pandas as pd

from edi_835_parser import parse
from reconciliation import (
    BprShare,
    DepositGroup,
    DepositRecord,
    FeeAllowance,
    FeeShare,
    FeeVoucher,
    InfeasiblePlan,
    Ledger,
    MissingBprAmount,
    ReconciliationError,
    dollars_to_cents,
    load_remittance,
    solve_fees,
    solve_global,
)

REMIT = 'remittances'
FEE = 'BANK_FEE'


def show_allocations(title, allocations):
    print(f'\n{title}')
    print(f'{"原发生号":<12}{"银行轨迹":<10}{"BPR原额(分)":<12}{"扣费(分)":<10}'
          f'{"净额(分)":<10}费用约束来源')
    for a in allocations:
        print(f'{a.origin_id:<12}{a.trace:<10}{a.bpr_cents:<14}{a.fee_cents:<11}'
              f'{a.net_cents:<11}{a.source_file}')


def show_evidence(evidence):
    print('  费项证据:')
    for key, value in evidence.items():
        if key == 'transactions':
            for tx in value:
                print(f'    原交易 {tx["origin_id"]}: BPR={tx["bpr_cents"]}分, '
                      f'轨迹={tx["trace"]}, 许可扣费={tx["allowed_fee_cents"]}, '
                      f'凭证={tx["source_file"]}')
        else:
            print(f'    {key}: {value}')


print('=' * 78)
print('0. 金额精度: 一律整数分; BPR 缺项不当零')
print('=' * 78)
print(f'  float 直乘: 1.01*100 = {1.01 * 100!r}, 0.20*100 = {0.20 * 100!r}')
print(f'  精确换算:   dollars_to_cents(1.01) = {dollars_to_cents(1.01)}, '
      f'dollars_to_cents(-0.20) = {dollars_to_cents(-0.20)}')
try:
    load_remittance(f'{REMIT}/remit_no_bpr_amount.835', 'ORIGIN-D', 'TRN-9002')
except MissingBprAmount as exc:
    print(f'  BPR 缺额文件: 拒绝对账并报错 -> {exc}')

print()
print('=' * 78)
print('1. 本批对账: 甲/乙应收各 101 分, 丙退款 20 分, 银行实到 179 分, 费用 3 分')
print('=' * 78)

trace_table = {  # 外部提供的轨迹表, 不依赖 835 内是否有结构化 TRN
    'ORIGIN-A': ('remit_a.835', 'TRN-9001'),
    'ORIGIN-B': ('remit_b.835', 'TRN-9001'),   # 该 835 无 TRN 段
    'ORIGIN-C': ('remit_c_refund.835', 'TRN-9001'),
    'ORIGIN-X': ('remit_unmapped.835', 'TRN-9001'),  # 同轨迹但未列入映射单
}
remittances = {
    origin: load_remittance(f'{REMIT}/{file}', origin, trace)
    for origin, (file, trace) in trace_table.items()
}
for origin, rem in remittances.items():
    print(f'  解析 {rem.source_file}: 原发生号={origin}, BPR={rem.bpr_cents} 分')

mapping_sheet = {  # 签批单: 哪几笔合入本次付款, 各允许扣哪些手续费
    'ORIGIN-A': (FeeAllowance(FEE, choices=(1, 2)),),
    'ORIGIN-B': (FeeAllowance(FEE, minimum=0, maximum=2),),
    'ORIGIN-C': (),  # 退款不得扣费
}
mapped = [remittances['ORIGIN-A'], remittances['ORIGIN-B'], remittances['ORIGIN-C']]
DEPOSIT = 179

plan = solve_fees(mapped, mapping_sheet, DEPOSIT, FEE)
show_allocations('\n对账方案 (按扣后正数款极差最小; 并列时较早交易少扣):', plan)
nets = {a.origin_id: a.net_cents for a in plan}
assert (nets['ORIGIN-A'], nets['ORIGIN-B'], nets['ORIGIN-C']) == (100, 99, -20)
assert sum(a.net_cents for a in plan) == DEPOSIT
print('  -> 甲 100 / 乙 99 / 丙 -20; 甲乙 BPR 相同仍各自独立成行, 不抵并')

print('\n1b. 撤销乙的扣费许可后复验:')
revoked = dict(mapping_sheet, **{'ORIGIN-B': ()})
try:
    solve_fees(mapped, revoked, DEPOSIT, FEE)
except InfeasiblePlan as exc:
    print(f'  不可行: {exc}')
    show_evidence(exc.evidence)

print('\n1c. 同轨迹号但未列入映射单的 835 (ORIGIN-X, BPR 50 分):')
required_with = sum(r.bpr_cents for r in mapped) - DEPOSIT
print(f'  本批费用仍只按映射单内交易分摊: 应收合计 182 - 实到 179 = {required_with} 分, '
      f'不因 ORIGIN-X 增加; 该件标记为未映射, 不参与本批')

print()
print('=' * 78)
print('2. 原有按服务展开的 DataFrame (解析器原生输出)')
print('=' * 78)
frames = [parse(f'{REMIT}/{file}').transaction_sets[0].to_dataframe()
          for file in ('remit_a.835', 'remit_b.835', 'remit_c_refund.835')]
df = pd.concat(frames)
cols = ['marker', 'code', 'charge_amount', 'paid_amount', 'payer',
        'transaction_date', 'icn']
print(df[cols].to_string(index=False))
df = df.assign(
    charge_cents=df['charge_amount'].map(dollars_to_cents),
    paid_cents=df['paid_amount'].map(dollars_to_cents),
)
print('\n精确到分后:')
print(df[['marker', 'code', 'charge_cents', 'paid_cents']].to_string(index=False))

print()
print('=' * 78)
print('3. 共享一张手续费凭据的两个入账户组 (凭据共 3 分, 各组只许扣 2 分)')
print('=' * 78)
g1 = load_remittance(f'{REMIT}/remit_g1.835', 'ORIGIN-G1', 'TRN-7001')
g2 = load_remittance(f'{REMIT}/remit_g2.835', 'ORIGIN-G2', 'TRN-7002')
voucher = FeeVoucher('VCH-3CENT', FEE, total_cents=3)
group_mapping = {
    'ORIGIN-G1': (FeeAllowance(FEE, minimum=0, maximum=2),),
    'ORIGIN-G2': (FeeAllowance(FEE, minimum=0, maximum=2),),
}
group1 = DepositGroup('DEP-1', 'TRN-7001', 99, (g1,))
group2 = DepositGroup('DEP-2', 'TRN-7002', 99, (g2,))

for group in (group1, group2):
    solo = solve_fees(group.remittances, group_mapping, group.deposit_cents, FEE)
    print(f'  单验 {group.deposit_id}: 可行 -> '
          f'{[(a.origin_id, a.fee_cents, a.net_cents) for a in solo]}')
try:
    solve_global((group1, group2), group_mapping, voucher)
except InfeasiblePlan as exc:
    print(f'  合并验收: 全局不可行 -> {exc}')
    show_evidence(exc.evidence)

print()
print('=' * 78)
print('4. 撤销一笔入账并重确认为两个不等分次 (凭据总额 4 分的可成交情形)')
print('=' * 78)
voucher4 = FeeVoucher('VCH-4CENT', FEE, total_cents=4)
ledger = Ledger([voucher4], {'ORIGIN-G1': 101, 'ORIGIN-G2': 101, 'ORIGIN-G3': 11})
ledger.book(DepositRecord('DEP-1', 'TRN-7001', 99,
                          bpr_shares=(BprShare('ORIGIN-G1', 101),),
                          fee_shares=(FeeShare('VCH-4CENT', FEE, 2),)))
ledger.book(DepositRecord('DEP-2', 'TRN-7002', 99,
                          bpr_shares=(BprShare('ORIGIN-G2', 101),),
                          fee_shares=(FeeShare('VCH-4CENT', FEE, 2),)))
print('  已入账 DEP-1/DEP-2 各 99 分, 各持凭据费用 2 分, '
      f'凭据可用余额 = {ledger.voucher_available("VCH-4CENT")} 分')

ledger.request_reversal('DEP-1')
print(f'  撤销申请后未确认: DEP-1 份额仍被持有, 可用余额 = '
      f'{ledger.voucher_available("VCH-4CENT")} 分')
try:
    ledger.book(DepositRecord('DEP-X', 'TRN-7099', 10,
                              bpr_shares=(BprShare('ORIGIN-G3', 11),),
                              fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)))
except ReconciliationError as exc:
    print(f'  此时动用凭据被拒 (DEP-1/DEP-2 持有的 4 分均未释放): {exc}')
try:
    ledger.confirm_reversal('DEP-1', 'TRN-7001', 98)
except ReconciliationError as exc:
    print(f'  金额不符的确认被拒: {exc}')
ledger.confirm_reversal('DEP-1', 'TRN-7001', 99)
print(f'  精确确认后: DEP-1 份额释放, 可用余额 = '
      f'{ledger.voucher_available("VCH-4CENT")} 分')

ledger.close('ORIGIN-G2')
try:
    ledger.replace('DEP-1', [
        DepositRecord('DEP-1A', 'TRN-7001', 50,
                      bpr_shares=(BprShare('ORIGIN-G1', 45), BprShare('ORIGIN-G2', 6)),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
        DepositRecord('DEP-1B', 'TRN-7001', 49,
                      bpr_shares=(BprShare('ORIGIN-G1', 50),),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
    ])
except ReconciliationError as exc:
    print(f'  触碰已结案交易 ORIGIN-G2 的替换被拒: {exc}')
try:
    ledger.replace('DEP-1', [
        DepositRecord('DEP-1A', 'TRN-7001', 50,
                      bpr_shares=(BprShare('ORIGIN-G1', 53),),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 3),)),
        DepositRecord('DEP-1B', 'TRN-7001', 49,
                      bpr_shares=(BprShare('ORIGIN-G1', 48),),
                      fee_shares=(FeeShare('VCH-4CENT', FEE, 0),)),
    ])
except ReconciliationError as exc:
    print(f'  超凭据余额的替换被拒: {exc}')
print(f'  两次失败均未发布半份方案: 版本数 = {len(ledger.versions)}, '
      f'DEP-1 替换未发生 = {"DEP-1A" not in ledger.deposits}')

ledger.replace('DEP-1', [
    DepositRecord('DEP-1A', 'TRN-7001', 50,
                  bpr_shares=(BprShare('ORIGIN-G1', 51),),
                  fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
    DepositRecord('DEP-1B', 'TRN-7001', 49,
                  bpr_shares=(BprShare('ORIGIN-G1', 50),),
                  fee_shares=(FeeShare('VCH-4CENT', FEE, 1),)),
])
print('  合法替换已发布: DEP-1A=50 (51-1), DEP-1B=49 (50-1); '
      'ORIGIN-G1 的 101 分原款全量对上且每分只归一次')
print(f'  ORIGIN-G1 已归集 = {ledger.attributed("ORIGIN-G1")} / 101 分, '
      f'凭据可用余额 = {ledger.voucher_available("VCH-4CENT")} 分')

print('\n  可读的历史版本 (旧版本保留, 已结案交易不变):')
for v in ledger.versions:
    ids = ', '.join(f'{d.deposit_id}:{d.amount_cents}[{d.status.value}]' for d in v.deposits)
    print(f'    v{v.version} {v.action} -> {ids} {v.note}')
