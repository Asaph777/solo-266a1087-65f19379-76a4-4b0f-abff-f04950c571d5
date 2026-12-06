"""单跳 PFC 水线试配的离散拍仿真核心。

拍 (tick) 从 1 开始计数。每个拍严格按以下顺序处理：

1. 若本拍有控制信号到达上游，上游先切换「发送 / 暂停」状态；
2. 上游把本拍新进入的帧与此前滞留的帧合并，按每拍发送上限 S 发入链路；
   暂停状态下一帧不发，未发出的帧全部留在上游；
3. 链路上 D 拍前发出的数据帧到达交换机接收队列，队列装不下的部分记为丢帧；
4. 交换机按每拍出队上限 R 出队；
5. 出队后按高/低水线决定本拍末是否发出 PAUSE / RESUME 信号，
   信号同样经过 D 拍单程延迟后才到达上游。

数据帧与控制信号使用同一个单程延迟 D，符合题目「都按该延迟到达」的要求。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

PAUSE = "PAUSE"
RESUME = "RESUME"

# 128 位滚动指纹参数（FNV-1a 风格的字混合），用于识别「收发轨迹完全相同」
# 的水线组合。只用确定性整数运算，避免 Python 内置 hash 的随机化。
_FP_MASK = (1 << 128) - 1
_FP_PRIME = 0x1000000000000000000000000000000013B
_FP_BASIS = 0x6C62272E07BB014262B821756295C58D
_FP_MIX = 0x9E3779B97F4A7C15


class _TraceFingerprint:
    """逐拍混合「收发轨迹」关键字段，结束时给出 128 位指纹。

    参与混合的字段正是决定一帧如何被发送、在途、到达、入队、出队以及
    控制信号如何投递的状态；水线 L/H 本身不参与（它们只通过本拍是否
    发出 PAUSE/RESUME 影响轨迹，而 emit 已在字段中）。
    """

    __slots__ = ("h",)

    def __init__(self) -> None:
        self.h = _FP_BASIS

    def feed(self, *values: int) -> None:
        h = self.h
        for x in values:
            x &= _FP_MASK
            # 两路混合：先把整数打散，再做 FNV 式乘加
            h ^= (x ^ ((x >> 23) * _FP_MIX)) & _FP_MASK
            h = (h * _FP_PRIME) & _FP_MASK
            h ^= (x + _FP_MIX) & _FP_MASK
            h = (h * _FP_PRIME) & _FP_MASK
        self.h = h

    def digest(self) -> str:
        return f"{self.h:032x}"


def _signal_code(sig: Optional[str]) -> int:
    if sig == PAUSE:
        return 1
    if sig == RESUME:
        return 2
    return 0


@dataclass
class SimResult:
    # 输入参数回显
    C: int
    S: int
    R: int
    D: int
    L: int
    H: int
    arrivals: list[int]

    # 结果指标
    feasible: bool                      # 无丢帧且最终排空
    dropped: int
    peak_queue: int                     # 队列峰值（按入队后瞬间占用统计）
    pause_events: int                   # 交换机发出 PAUSE 的次数（下降沿计数）
    last_dequeue_tick: Optional[int]    # 最后一次出队的拍号
    horizon: int                        # 实际仿真到的拍数
    reason: Optional[str] = None        # 不可行时的原因
    overflow_tick: Optional[int] = None # 首次丢帧发生的拍号
    replay: list[dict] = field(default_factory=list)
    trace_key: str = ""                 # 逐拍收发轨迹指纹（相同轨迹 => 相同结论）


def simulate(
    C: int,
    S: int,
    R: int,
    D: int,
    arrivals: list[int],
    L: int,
    H: int,
    capture: bool = True,
    max_ticks: Optional[int] = None,
    queue_capacity_override: Optional[int] = None,
) -> SimResult:
    """跑一次完整仿真。

    capture=False 时不保留逐拍回放，搜索水线时用来降低开销。
    queue_capacity_override 用于「无限队列」诊断：把容量临时改大，
    测出无损所需的最小队列峰值。
    """
    if not (0 <= L < H):
        raise ValueError("水线必须满足 0 <= 低水线 L < 高水线 H")
    cap = C if queue_capacity_override is None else queue_capacity_override
    if H > cap:
        raise ValueError("高水线 H 不能超过队列容量")

    total = sum(arrivals)
    if max_ticks is None:
        # R>=1 时每拍至少出队 1 帧；额外按控制环路可能的循环次数留足上界
        # （仅作兜底，正常仿真都会在排空/丢帧时提前返回）。
        max_ticks = max(
            len(arrivals) + 2 * D + total + 100,
            total * (2 * D + 2) + len(arrivals) + 100,
        )

    q = 0                       # 交换机接收队列当前占用
    up_backlog = 0              # 上游滞留（暂停期间未发出）的帧
    up_paused = False           # 上游当前是否处于暂停态
    sw_paused = False           # 交换机侧水线状态（是否已发 PAUSE 未恢复）
    in_flight: dict[int, int] = {}   # 到达拍 -> 链路上的数据帧数
    signals: dict[int, str] = {}     # 到达拍 -> 控制信号
    dropped = 0
    peak = 0
    pause_events = 0
    last_deq_tick: Optional[int] = None
    dequeued_total = 0
    overflow_tick: Optional[int] = None
    replay: list[dict] = []
    fp = _TraceFingerprint()

    t = 1
    while t <= max_ticks:
        # 1. 控制信号到达上游，上游切换状态
        sig = signals.pop(t, None)
        if sig is not None:
            up_paused = sig == PAUSE

        # 2. 上游发送：本拍新帧 + 历史滞留帧
        new_in = arrivals[t - 1] if t <= len(arrivals) else 0
        offered = up_backlog + new_in
        if up_paused:
            sent = 0
            up_backlog = offered
        else:
            sent = min(S, offered)
            up_backlog = offered - sent
        if sent:
            in_flight[t + D] = in_flight.get(t + D, 0) + sent

        # 3. 数据帧到达交换机，入队，装不下记丢帧
        link_in = in_flight.pop(t, 0)
        q_before_in = q
        room = cap - q
        accepted = min(link_in, room)
        drop_tick = link_in - accepted
        if drop_tick and overflow_tick is None:
            overflow_tick = t
        dropped += drop_tick
        q += accepted
        q_after_in = q
        if q > peak:  # 峰值按入队后的瞬间占用统计（丢帧也发生在这个时刻）
            peak = q

        # 4. 出队
        deq = min(R, q)
        q -= deq
        dequeued_total += deq
        if deq:
            last_deq_tick = t

        # 5. 出队后按水线发控制信号（滞回：PAUSE 后必须等到 q<=L 才 RESUME）
        emit = None
        emit_due = None
        if not sw_paused and q >= H:
            emit = PAUSE
            emit_due = t + D
            signals[emit_due] = PAUSE
            sw_paused = True
            pause_events += 1
        elif sw_paused and q <= L:
            emit = RESUME
            emit_due = t + D
            signals[emit_due] = RESUME
            sw_paused = False

        if capture:
            replay.append(
                {
                    "tick": t,
                    "sig_in": sig or "",
                    "up_paused": up_paused,
                    "new_in": new_in,
                    "up_backlog_before": offered - new_in,
                    "up_offered": offered,
                    "up_sent": sent,
                    "up_backlog_after": up_backlog,
                    "in_flight_after": sum(in_flight.values()),
                    "link_in": link_in,
                    "q_before_in": q_before_in,
                    "dropped": drop_tick,
                    "q_after_in": q_after_in,
                    "deq": deq,
                    "q_after_deq": q,
                    "emit": emit or "",
                    "emit_due": emit_due,
                }
            )

        # 无论是否保留回放，都累计收发轨迹指纹（搜索去重/共用结论用）
        fp.feed(
            t, _signal_code(sig), int(up_paused), new_in, offered, sent,
            up_backlog, sum(in_flight.values()), link_in, q_before_in,
            drop_tick, q_after_in, deq, q, _signal_code(emit),
            emit_due if emit_due is not None else -1,
        )
        trace_key = fp.digest()

        # 终止判定：出现丢帧即可停止（搜索场景）
        if dropped > 0:
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=False, dropped=dropped, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t, reason=_drop_reason(replay, cap),
                overflow_tick=overflow_tick, replay=replay,
                trace_key=trace_key,
            )

        # 稳态提前终止（放在本拍发送登记之后，新发出的帧已进入 in_flight）：
        # 仅 R=0 需要——不再有新帧进入上游、链路与信号都已排空，剩余帧只
        # 分布在队列与上游滞留中且永远无法排空，用于无解场景快速失败。
        if (
            R == 0
            and t >= len(arrivals)
            and not in_flight
            and not signals
            and (q + up_backlog) > 0
        ):
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=False, dropped=dropped, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t,
                reason=(
                    f"第 {t} 拍起系统已无在途帧，但队列仍有 {q} 帧、"
                    f"上游滞留 {up_backlog} 帧，且每拍出队上限 R=0，"
                    "这些帧永远无法排空。"
                ),
                overflow_tick=overflow_tick, replay=replay,
                trace_key=trace_key,
            )

        # 全部帧无损出队，且链路 / 上游都没有残留。
        # 还要等挂起的控制信号（如最后一帧出队触发的 RESUME）投递完毕，
        # 否则回放里看不到信号到达上游，无法核对信号延迟。
        if (
            dequeued_total == total
            and q == 0
            and not in_flight
            and up_backlog == 0
            and not signals
        ):
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=True, dropped=0, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t, replay=replay, trace_key=trace_key,
            )
        t += 1

    return SimResult(
        C, S, R, D, L, H, arrivals,
        feasible=False, dropped=dropped, peak_queue=peak,
        pause_events=pause_events, last_dequeue_tick=last_deq_tick,
        horizon=max_ticks,
        reason=f"仿真 {max_ticks} 拍后队列仍未排空（出队上限 R={R}，可能为 0）",
        overflow_tick=overflow_tick, replay=replay, trace_key=trace_key,
    )


def _drop_reason(replay: list[dict], cap: int) -> str:
    if not replay:
        return "发生丢帧"
    row = replay[-1]
    max_link = max(r["link_in"] for r in replay)
    if max_link > cap:
        return (
            f"第 {row['tick']} 拍有 {row['link_in']} 帧同时到达接收队列，"
            f"超过队列容量 {cap}：单拍到达峰值 {max_link} > 容量，"
            "PFC 无法在一帧之内腾出纳管空间，必然丢帧。"
        )
    return (
        f"第 {row['tick']} 拍到达 {row['link_in']} 帧时队列已占用 "
        f"{row['q_before_in']} 帧、仅剩 {cap - row['q_before_in']} 个空位"
        f"（容量 {cap}）：暂停信号经链路延迟到达上游之前，"
        "链路上的在途帧仍会持续到达并堆满队列。"
    )


@dataclass(frozen=True)
class Verdict:
    """一次水线试配的轻量结论（不保留回放），可被缓存与轨迹等价组合共用。"""

    feasible: bool
    dropped: int
    peak_queue: int
    pause_events: int
    last_dequeue_tick: Optional[int]
    horizon: int
    overflow_tick: Optional[int]
    trace_key: str


@lru_cache(maxsize=256000)
def verdict_cached(
    C: int,
    S: int,
    R: int,
    D: int,
    arrivals_key: tuple[int, ...],
    L: int,
    H: int,
    cap_override: Optional[int],
) -> Verdict:
    """按完整输入缓存的轻量仿真结论。

    搜索中每个 (L, H) 只实际仿真一次；跨请求/跨诊断的完全相同组合
    直接复用结论。arrivals 用元组作可哈希键。
    """
    r = simulate(
        C=C, S=S, R=R, D=D, arrivals=list(arrivals_key),
        L=L, H=H, capture=False, queue_capacity_override=cap_override,
    )
    return Verdict(
        feasible=r.feasible,
        dropped=r.dropped,
        peak_queue=r.peak_queue,
        pause_events=r.pause_events,
        last_dequeue_tick=r.last_dequeue_tick,
        horizon=r.horizon,
        overflow_tick=r.overflow_tick,
        trace_key=r.trace_key,
    )


def cache_info() -> "tuple[int, int, int, int]":
    """返回 verdict_cached 的 (hits, misses, maxsize, currsize)。"""
    info = verdict_cached.cache_info()
    return info.hits, info.misses, info.maxsize, info.currsize


def cache_clear() -> None:
    verdict_cached.cache_clear()


@dataclass
class SearchResult:
    feasible: bool
    C: int
    S: int
    R: int
    D: int
    arrivals: list[int]
    # 可行时
    L: Optional[int] = None
    H: Optional[int] = None
    feasible_H: list[int] = field(default_factory=list)
    # 每个可行 H 下取到的最大可行 L：[{"H": h, "L": l}, ...]，按 H 升序
    feasible_pairs: list[dict] = field(default_factory=list)
    best: Optional[SimResult] = None
    # 不可行时
    reason: Optional[str] = None
    failure: Optional[SimResult] = None
    min_capacity_needed: Optional[int] = None
    # 缓存/去重观测
    trace_classes: int = 0       # 本次搜索见到的不同收发轨迹数
    trace_shared: int = 0        # 轨迹相同而共用结论的组合次数
    # 极端规模下的预算兜底（常规/题述场景均为精确结果）
    min_cap_exact: bool = True   # 容量提示是否为全量枚举得到的全局最小
    feasible_truncated: bool = False  # 可行 H 清单是否因评估预算未扫完


# 单次搜索中逐水线评估的预算（每次评估通常只有数拍至数十拍）。
# 题述场景仅需约 80 次评估；预算只在 C=5000 且流量极端过载时兜底，
# 保证 HTTP 请求不会长时间占用 worker。
SEARCH_EVAL_BUDGET = 600_000
MIN_CAP_EVAL_BUDGET = 120_000


def _minimum_capacity_with_reselection(
    C: int, S: int, R: int, D: int, arrivals: list[int], seed_cap: int,
    budget: int = MIN_CAP_EVAL_BUDGET, deadline_s: Optional[float] = 20.0,
) -> "tuple[int, bool]":
    """允许重选 (L, H) 时，让整批帧无损出队所需的最小队列容量。

    对任意水线组合，其「最小可用容量」= max(H, 该策略在不限容量下的
    队列峰值)：容量取该值时 H 合法（H<=容量）且队列永不溢出，逐拍轨迹
    与不限容量诊断一致。只需枚举 H < 当前最优容量（H>=最优值时
    req>=H 不可能更优），L 全量扫描。

    评估次数预算或墙钟预算耗尽时返回当前最优值与 exact=False；该值本身
    由某个已枚举组合（或种子水线）保证可行，只是不保证全局最小。
    """
    akey = tuple(arrivals)
    total = sum(arrivals)
    best = seed_cap
    used = 0
    deadline = time.monotonic() + deadline_s if deadline_s is not None else None

    def required(L: int, H: int) -> int:
        cap = max(total, H)  # >= total 保证诊断中不发生容量截断；>= H 通过校验
        v = verdict_cached(C, S, R, D, akey, L, H, cap)
        return max(H, v.peak_queue)

    H = 1
    while H < best:
        for L in range(H):  # 容量提示要求全局最优，L 必须全扫
            if deadline is not None and time.monotonic() >= deadline:
                return best, False
            req = required(L, H)
            used += 1
            if req < best:
                best = req
            if used >= budget:
                return best, False
        H += 1
    return best, True


def find_waterlines(
    C: int, S: int, R: int, D: int, arrivals: list[int]
) -> SearchResult:
    """搜索一对能让整批帧无损出队的 (低水线 L, 高水线 H)。

    与旧版「固定 L=0 扫 H」不同，这里对每个 H 都扫描全部 L——滞回控制
    是带延迟的闭环，L 与 H 并非单调关系（存在 L=0 丢帧而 L=1 无损的
    配置，见题述 C=9,S=7,R=1,D=2,arrivals=[3,1,0,3,11]）。

    选优规则（工程上偏向保护余量最大、且 RESUME 尽早）：
      1. H 从小到大枚举，列出当前容量下所有「存在某个 L 可无损」的 H；
      2. 对每个 H 从大到小扫 L，第一个可行的 L 即该 H 下最大可行 L；
      3. 推荐最小可行 H，搭配该 H 下的最大可行 L；
      4. 容量提示在全部 (L,H) 上求最小可用容量（允许重选水线）。

    性能：
      - 开环（完全不发 PAUSE）轨迹峰值 p0 之上的 H 永远不会触发水线，
        任意 L 都等价且可行，整段 H 一次计入；
      - 相同逐拍收发轨迹的组合通过 trace_key 共用同一份结论；
      - verdict_cached 按完整输入缓存，重复组合不重复仿真；
      - 典型情况下每个 H 只需试 L=H-1 一次（多数配置所有 L 都可行），
        C=5000 也只有 O(C) 次实际仿真。
    """
    total = sum(arrivals)
    akey = tuple(arrivals)
    base_kwargs = dict(C=C, S=S, R=R, D=D, arrivals=arrivals)

    # 诊断 1：出队能力为 0，队列只进不出——任何水线都无法排空
    if R == 0:
        failure = simulate(L=0, H=1, capture=True, **base_kwargs)
        reason = (
            "每拍出队上限 R=0，队列只进不出：即使 PFC 把后续帧挡在"
            "上游，已入队的帧也永远无法排空，不存在无损出队的水线。"
        )
        if failure.overflow_tick is not None and failure.reason:
            reason += f" 失败回放另显示：{failure.reason}"
        return SearchResult(
            feasible=False, reason=reason, failure=failure,
            min_capacity_needed=None, **base_kwargs,
        )

    # 轨迹指纹 -> 结论：收发轨迹完全相同的水线组合共用同一结论
    trace_index: dict[str, Verdict] = {}
    trace_shared = 0

    def evaluate(L: int, H: int, cap_override: Optional[int] = None) -> Verdict:
        nonlocal trace_shared
        v = verdict_cached(C, S, R, D, akey, L, H, cap_override)
        shared = trace_index.get(v.trace_key)
        if shared is not None:
            trace_shared += 1
            return shared
        trace_index[v.trace_key] = v
        return v

    # 开环参考轨迹（不限容量）：H 取任何拍都不可能触及的大值、容量同步
    # 放大，控制器全程不发 PAUSE，得到无 PFC 时的队列峰值 p0。
    big = max(total, C) + 1
    ref = verdict_cached(C, S, R, D, akey, 0, big, big)
    p0 = ref.peak_queue
    trace_index.setdefault(ref.trace_key, ref)

    # 开环参考轨迹（真实容量 C）：R>=1 时 q_after_deq <= C-1，故 H=C
    # 永远不会触发水线，这正是「完全不加 PFC」在当前容量下的轨迹。
    open_c = simulate(L=0, H=C, capture=False, **base_kwargs)

    # 快速无解闸门（严格、可证明）：数据最早在第 D+1 拍到达交换机，
    # PAUSE 最早第 D+1 拍发出、第 2D+1 拍到达上游，最早能抑制的发送
    # 所对应的数据最早第 3D+1 拍才到达。若开环轨迹在 t<=3D 就首次丢帧，
    # 则任何水线都无法改变这批已在链路上的帧，当前容量下必然无解，
    # 无需枚举上万组 (L,H)（极端大突发 + C=5000 时的性能保护）。
    early_uncontrollable = (
        open_c.overflow_tick is not None and open_c.overflow_tick <= 3 * D
    )

    # feasible_map: H -> 该 H 下最大可行 L
    feasible_map: dict[int, int] = {}
    H_star: Optional[int] = None
    L_star: Optional[int] = None
    feasible_truncated = False
    eval_count = 0

    if not early_uncontrollable:
        # 规则 A：H > p0 时 q_after_deq <= 入队后峰值 p0 < H，PAUSE 永不
        # 触发，任意 L 的轨迹都等于开环轨迹；H <= C 保证 p0 < C（此分支
        # 下开环在 C 内未发生早期丢帧），真实容量下不丢帧。
        collapse_lo = p0 + 1
        for H in range(collapse_lo, C + 1):
            feasible_map[H] = H - 1

        # H <= p0：逐个 H 降序扫 L，首个可行 L 即该 H 下最大可行 L。
        for H in range(1, min(C, p0) + 1):
            found_L: Optional[int] = None
            for L in range(H - 1, -1, -1):
                v = evaluate(L, H)
                eval_count += 1
                if v.feasible:
                    found_L = L
                    break
                if eval_count >= SEARCH_EVAL_BUDGET:
                    feasible_truncated = True
                    break
            if found_L is not None:
                feasible_map[H] = found_L
                if H_star is None:
                    H_star, L_star = H, found_L
            if feasible_truncated:
                break

        # 最小可行 H 落在开环坍缩段（受保护区间内无任何可行 L）
        if H_star is None and not feasible_truncated and collapse_lo <= C:
            H_star = collapse_lo
            L_star = H_star - 1

    feasible_H = sorted(feasible_map)
    feasible_pairs = [{"H": h, "L": feasible_map[h]} for h in feasible_H]
    trace_classes = len(trace_index)

    # 容量提示：允许重选水线时的全局最小容量
    min_cap_exact = True
    if H_star is not None and L_star is not None:
        # 成功路径：用推荐组合在真实容量下的峰值给一个紧的已知上界
        best_captured = simulate(
            L=L_star, H=H_star, capture=True, **base_kwargs
        )
        seed_cap = max(H_star, best_captured.peak_queue)
        min_cap, min_cap_exact = _minimum_capacity_with_reselection(
            C, S, R, D, arrivals, seed_cap
        )
        return SearchResult(
            feasible=True, L=L_star, H=H_star,
            feasible_H=feasible_H, feasible_pairs=feasible_pairs,
            best=best_captured, min_capacity_needed=min_cap,
            min_cap_exact=min_cap_exact,
            feasible_truncated=feasible_truncated,
            trace_classes=trace_classes, trace_shared=trace_shared,
            **base_kwargs,
        )

    # 无解路径（含早期不可控闸门与预算耗尽未找到方案）：
    # 失败回放沿用最保守水线 (L=0, H=1) 的完整逐拍轨迹，与历史页面/测试一致。
    failure = simulate(L=0, H=1, capture=True, **base_kwargs)
    v01 = verdict_cached(C, S, R, D, akey, 0, 1, max(total, 1))
    seed_cap = max(1, v01.peak_queue)
    if early_uncontrollable:
        # 早期突发在任何水线生效前就到达：容量提示以保守水线的不限容量
        # 峰值为种子；小规模序列仍做全量枚举以给出严格全局最小值。
        min_cap, min_cap_exact = _minimum_capacity_with_reselection(
            C, S, R, D, arrivals, seed_cap,
            budget=20_000, deadline_s=8.0,
        )
    else:
        min_cap, min_cap_exact = _minimum_capacity_with_reselection(
            C, S, R, D, arrivals, seed_cap,
        )

    if feasible_truncated:
        reason = (
            f"参数规模过大，自动搜索在 {SEARCH_EVAL_BUDGET} 次水线评估预算内"
            "未扫完所有 (L, H) 组合，未能确认无损方案；下方保留最保守水线 "
            "(L=0, H=1) 的失败回放。可适当减小到达序列/速率跨度后重试，"
            "或用手动试配逐个验证水线。"
        )
    elif early_uncontrollable:
        cap_word = "最小队列容量为" if min_cap_exact else "估算所需队列容量至少为"
        tail = (
            f"允许重选水线时，整批帧无损出队的{cap_word} {min_cap} 帧，"
            f"当前容量只有 {C} 帧，请扩容后重试。"
            if min_cap > C else
            f"当前容量 {C} 帧下该早期突发必然溢出，请增大容量或降低首拍突发。"
        )
        reason = (
            f"不存在无损水线：第 {open_c.overflow_tick} 拍就有帧到达并丢帧，"
            "早于 PFC 暂停信号经 D="
            f"{D} 拍延迟后所能影响的最早到达拍（第 {3 * D + 1} 拍），"
            "这批帧在任何水线下都已无法撤回。" + tail
        )
    elif min_cap > C:
        reason = (
            f"不存在无损水线：允许重选水线时，整批帧无损出队所需的"
            f"最小队列容量为 {min_cap} 帧，而当前容量只有 {C} 帧。"
            "PFC 暂停信号需要在上下游之间延迟生效，信号到达上游前"
            "已经在链路上的帧无法撤回，会继续到达并堆满队列；"
            f"把容量扩到 {min_cap} 帧并重新搜索水线即可配置出无损方案。"
        )
    else:
        reason = failure.reason or "所有 (L, H) 组合均无法让整批帧无损出队。"
    return SearchResult(
        feasible=False, reason=reason, failure=failure,
        min_capacity_needed=min_cap, feasible_H=[], feasible_pairs=[],
        min_cap_exact=min_cap_exact, feasible_truncated=feasible_truncated,
        trace_classes=trace_classes, trace_shared=trace_shared,
        **base_kwargs,
    )
