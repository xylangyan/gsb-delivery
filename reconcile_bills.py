"""
晚到两小时合计对账单的线性高斯对账（无额外过程耦合小样）

模型
----
先验：pykalman 已给出各小时估计 x 与联合协方差 P（本小样各小时独立，P 为对角阵）。
对账单是对历史若干小时的“延迟线性观测”：
        z = H x + v,  v ~ N(0, R)
完全可信的合计 => R = 0；若合计本身有计量误差，给 R > 0 即可，公式不变。
更新为标准卡尔曼观测更新（等价于条件高斯 x | z）：
        S = H P H' + R
        K = P H' S^{-1}
        x+ = x + K (z - H x)
        P+ = P - K S K'
要点：
1. 合计的修正按 H 的系数摊回原成员小时，而不是记到最后一个小时名下；
2. 多张单一次性联立（等价于带完整协方差更新的逐张更新），共享小时只解一次；
3. 按对账单 ID 去重：复送同一张单不会再次进入 H，后验不变得更确定；
4. 不在任何一张单里的小时，对应 H 列为 0，增益为 0，估计与方差原样保留。
"""

import numpy as np

np.set_printoptions(precision=4, suppress=True, linewidth=120)


def kf_update(x, P, H, z, R=None):
    """一次线性高斯观测更新，返回新均值、新协方差、增益、新息。"""
    H = np.atleast_2d(H).astype(float)
    z = np.atleast_1d(z).astype(float)
    m = H.shape[0]
    if R is None:
        R = np.zeros((m, m))
    R = np.atleast_2d(R).astype(float)
    S = H @ P @ H.T + R
    # K = P H' S^{-1}，用 solve 比直接求逆稳定
    K = np.linalg.solve(S.T, (P @ H.T).T).T
    innov = z - H @ x
    x_new = x + K @ innov
    P_new = P - K @ S @ K.T
    P_new = (P_new + P_new.T) / 2.0
    return x_new, P_new, K, innov


def apply_bills(x, P, bills):
    """按凭据 ID 去重后，把不同对账单堆成一个 H 做联立更新，并登记凭据台账。"""
    seen = set()
    rows, zs, rs, ledger = [], [], [], []
    for bill in bills:
        if bill["id"] in seen:
            ledger.append(
                dict(id=bill["id"], status="duplicate-skipped",
                     members=bill["members"], value=bill["value"])
            )
            continue
        seen.add(bill["id"])
        row = np.zeros(len(x))
        for idx, weight in bill["members"]:
            row[idx] = weight
        rows.append(row)
        zs.append(bill["value"])
        rs.append(float(bill.get("R", 0.0)))
        ledger.append(
            dict(id=bill["id"], status="applied",
                 members=bill["members"], value=bill["value"])
        )
    if not rows:
        return x.copy(), P.copy(), ledger
    H = np.array(rows)
    z = np.array(zs)
    R = np.diag(rs)
    x_new, P_new, _, _ = kf_update(x, P, H, z, R)
    return x_new, P_new, ledger


def report(title, names, x, P, x0, P0, independent, ledger, constraints):
    print("=" * 78)
    print(title)
    print("-" * 78)
    covering = {i: [] for i in range(len(names))}
    for item in ledger:
        if item["status"] == "applied":
            for idx, _ in item["members"]:
                covering[idx].append(item["id"])
    print(f"{'小时':<6}{'独立读数':<10}{'先验均值':<10}{'先验方差':<10}"
          f"{'后验均值':<10}{'后验方差':<10}  凭据")
    for i, name in enumerate(names):
        print(f"{name:<6}{('有' if independent[i] else '无'):<10}"
              f"{x0[i]:<10.4f}{P0[i, i]:<10.4f}{x[i]:<10.4f}{P[i, i]:<10.4f}"
              f"  {covering[i] if covering[i] else '-'}")
    print("\n联合误差（后验协方差矩阵 P+）：")
    print(P)
    print("\n凭据台账：")
    for item in ledger:
        members = "+".join(names[idx] for idx, _ in item["members"])
        print(f"  {item['id']:<4} {item['status']:<18} "
              f"{members} = {item['value']:.4f}")
    print("\n约束校验（应全部为 0：合计值严格满足，合计方向方差为 0）：")
    for bill_id, H_row, value in constraints:
        resid = float(H_row @ x - value)
        var_total = float(H_row @ P @ H_row)
        print(f"  {bill_id}: 合计残差={resid:+.2e}  合计方向方差={var_total:+.2e}")
    print("=" * 78 + "\n")


# ----------------------------------------------------------------------
# 场景 1：一张完全可信的两小时合计，第三个小时不在单内
# ----------------------------------------------------------------------
names1 = ["h1", "h2", "h3"]
x1_0 = np.array([10.0, 10.0, 8.0])
P1_0 = np.diag([1.0, 4.0, 2.0]).astype(float)
independent1 = [True, True, True]
bill_A1 = dict(id="A1", members=[(0, 1.0), (1, 1.0)], value=25.0)
x1, P1, ledger1 = apply_bills(x1_0, P1_0, [bill_A1])
constraints1 = [("A1", np.array([1.0, 1.0, 0.0]), 25.0)]
report("场景1：合计单 A1（h1+h2=25，完全可信），h3 不在单内",
       names1, x1, P1, x1_0, P1_0, independent1, ledger1, constraints1)

# ----------------------------------------------------------------------
# 场景 2：两张共享 h2 的合计单，联立求解；再复送 A1 验证去重
# ----------------------------------------------------------------------
names2 = ["h1", "h2", "h3"]
x2_0 = np.array([10.0, 10.0, 10.0])
P2_0 = np.diag([1.0, 4.0, 9.0]).astype(float)
independent2 = [True, True, False]  # h3 当晚无独立传感器读数，只有模型先验
bill_B1 = dict(id="B1", members=[(0, 1.0), (1, 1.0)], value=25.0)
bill_B2 = dict(id="B2", members=[(1, 1.0), (2, 1.0)], value=27.0)

# 2a. 正确做法：两张单一次性联立（第三张是 B1 的复送件）
x2_joint, P2_joint, ledger2 = apply_bills(
    x2_0, P2_0, [bill_B1, bill_B2, dict(bill_B1)]
)
constraints2 = [
    ("B1", np.array([1.0, 1.0, 0.0]), 25.0),
    ("B2", np.array([0.0, 1.0, 1.0]), 27.0),
]
report("场景2：B1（h1+h2=25）与 B2（h2+h3=27）共享 h2，联立；末尾 B1 为复送件",
       names2, x2_joint, P2_joint, x2_0, P2_0, independent2, ledger2, constraints2)

# 2b. 对照：带完整协方差更新的逐张更新，必须与联立结果完全一致
x_seq, P_seq = x2_0.copy(), P2_0.copy()
for bill in (bill_B1, bill_B2):
    H_row = np.zeros(3)
    for idx, w in bill["members"]:
        H_row[idx] = w
    x_seq, P_seq, _, _ = kf_update(x_seq, P_seq, H_row, bill["value"])
print("逐张（含协方差更新）与联立一致：",
      np.allclose(x_seq, x2_joint), np.allclose(P_seq, P2_joint))

# 2c. 反例：只按来件先后摊均值、不更新协方差（“各加一次就结束”）
x_naive, P_naive = x2_0.copy(), P2_0.copy()
for bill in (bill_B1, bill_B2):
    idxs = [idx for idx, _ in bill["members"]]
    prior_sum = x_naive[idxs].sum()
    gap = bill["value"] - prior_sum
    weights = np.array([P2_0[idx, idx] for idx in idxs])
    weights = weights / weights.sum()
    for k, idx in enumerate(idxs):
        x_naive[idx] += gap * weights[k]
print("反例（只摊均值、不携协方差）的均值：", x_naive)
print("反例下 B1 合计残差 =", x_naive[0] + x_naive[1] - 25.0,
      "（非 0：第一张单被第二次调整破坏，共享段被重复记账）\n")

# 2d. 若不去重、强行对已满足的精确约束再更新一次：S 奇异，数值上无法执行
H_B1 = np.array([[1.0, 1.0, 0.0]])
S_after = H_B1 @ P2_joint @ H_B1.T
print("复送件若强行再更新，其新息协方差 S =",
      f"{max(0.0, float(np.squeeze(S_after))):.2e}",
      "（奇异矩阵，说明该方向已无不确定性，正确做法是去重跳过）\n")

# ----------------------------------------------------------------------
# 交叉验证：同样的更新用 pykalman.KalmanFilter.filter_update 复算
# ----------------------------------------------------------------------
from pykalman import KalmanFilter  # noqa: E402


def pykalman_update(x, P, H, z):
    n = len(x)
    m = len(np.atleast_1d(z))
    kf = KalmanFilter(
        transition_matrices=np.eye(n),
        transition_covariance=np.zeros((n, n)),
        observation_matrices=np.atleast_2d(H),
        observation_covariance=np.zeros((m, m)),
        initial_state_mean=x,
        initial_state_covariance=P,
    )
    mean, cov = kf.filter_update(
        x, P, observation=z,
        observation_matrix=np.atleast_2d(H),
        observation_covariance=np.zeros((m, m)),
    )
    return mean, cov


H1 = np.array([[1.0, 1.0, 0.0]])
xm, Pm = pykalman_update(x1_0, P1_0, H1, np.array([25.0]))
print("pykalman 复算场景1 均值：", xm, " 与本脚本一致：", np.allclose(xm, x1))
print("pykalman 复算场景1 协方差一致：", np.allclose(Pm, P1))

H2 = np.array([[1.0, 1.0, 0.0], [0.0, 1.0, 1.0]])
xm2, Pm2 = pykalman_update(x2_0, P2_0, H2, np.array([25.0, 27.0]))
print("pykalman 复算场景2 均值：", xm2, " 与联立结果一致：",
      np.allclose(xm2, x2_joint))
print("pykalman 复算场景2 协方差一致：", np.allclose(Pm2, P2_joint))
