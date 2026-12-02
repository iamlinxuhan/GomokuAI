# -*- coding: utf-8 -*-
"""引擎门面：``ai_move`` 走 C++ 服务端，其余一切留在本地。

## 这个文件现在是什么

重构前 ``engine.py`` 是 1936 行的完整引擎（位棋盘 / 全增量评估 / Negamax+PVS
/ 置换表 / 静止搜索 / VCF）。那些算法**一字未改**地搬到了 ``engine_local.py``，
本模块只剩"服务端连接 + 玩家抽象 + 降级"三件事。这样做的理由有两条：

1. **算法要能被独立测试。** ``tests/`` 与 ``tools/`` 里 300 多个用例直接 import
   ``engine_local`` 的私有实现（``_ZOBRIST`` / ``_LINE_MASKS`` / ``Board.diff``…）。
   把算法留在原处、只改导入路径，这些用例逻辑零改动即可继续守护重构不回归。
2. **降级必须是免费的。** C++ 服务端没编译、崩溃、或端口被占时，``ai_move``
   直接落到 ``engine_local.ai_move``。用户永远能下棋，只是慢一点。

## 为什么只有 ``ai_move`` 走 TCP

``main.py`` 从本模块取 9 个名字，但它们的**执行线程完全不同**：

* ``ai_move`` —— 在 ``AIWorker(QThread)`` 子线程里跑，是唯一的重活，也是唯一
  值得用 C++ 换算力的地方。
* ``check_win`` / ``win_line`` / ``opening_move`` / ``evaluate`` —— **全部在 UI
  主线程同步调用**（每落一子都要跑一遍）。把它们挪到 TCP 上等于让界面每手同步
  阻塞一次网络往返，与"UI 零卡顿"直接冲突。

另有一处硬约束：``main.py:1177`` 写的是 ``evaluate(Board.from_array(board), player)``
—— ``evaluate`` 的首参是 ``Board`` **实例**而非 ndarray，而 ``Board`` 有 12 个
``__slots__`` 字段的深度实现。保留本地 ``Board`` 是唯一能让那行不改的办法。

## 玩家抽象（为 PvP 预留）

``ai_move`` 不再直接调引擎，而是委托给一个 ``Player``。本轮有两个实现：
``RemoteAIPlayer``（TCP 请求 C++ 服务端）与 ``LocalAIPlayer``（本地兜底）。
将来的"玩家 vs 玩家"只需新增 ``HumanPlayer`` / 远程人类玩家，UI 一行不用改。

## 失败只降级、不报错（一条硬规则）

远程路径上的**任何**问题 —— 找不到可执行文件、bind 失败、``hello`` 对不上、
报文不合法、超时、对端关闭 —— 一律被翻译成"这次用本地引擎"，然后继续。
理由：这是一层纯粹的性能优化，它没有资格让一局正在下的棋中断。唯一**例外**
的是 ``evaluate`` 的刻度校验（见 ``_handshake``）：接错程序时宁可不连，因为
分值刻度错了会静默污染右栏那两张图，比慢一点糟得多。
"""

from __future__ import annotations

import atexit
import json
import os
import socket
import subprocess
import sys
import threading
import time

import config
import engine_local as _local

# ---------------------------------------------------------------------------
# 1. 再导出：算法之外的公开名字全部来自本地实现
# ---------------------------------------------------------------------------
#
# 这些名字被两个"不许改"的消费方按名字取用，少一个就 ImportError：
#
# * ``main.py:32``     —— BOARD_SIZE, Board, ai_move, check_win, evaluate,
#                         is_mate, new_game, opening_move, win_line
# * ``analysis.py:48`` —— BONUS_*, LINE_SCORES, LV_*, STATIC_MAX, is_mate
#
# ``ai_move`` 与 ``new_game`` 不在下面这段里 —— 它们是本模块重写的两个入口。

from engine_local import (  # noqa: E402
    BOARD_SIZE,
    BONUS_DOUBLE_FOUR,
    BONUS_DOUBLE_THREE,
    BONUS_FOUR_THREE,
    LINE_SCORES,
    LV_FOUR,
    LV_FOUR_LIVE,
    LV_ONE,
    LV_THREE_LIVE,
    LV_THREE_SLEEP,
    LV_TWO_LIVE,
    LV_TWO_SLEEP,
    STATIC_MAX,
    Board,
    check_win,
    evaluate,
    is_mate,
    opening_move,
    win_line,
)

__all__ = [
    "BOARD_SIZE", "Board", "ai_move", "check_win", "evaluate", "is_mate",
    "new_game", "opening_move", "win_line",
    "BONUS_DOUBLE_FOUR", "BONUS_DOUBLE_THREE", "BONUS_FOUR_THREE",
    "LINE_SCORES", "LV_FOUR", "LV_FOUR_LIVE", "LV_ONE", "LV_THREE_LIVE",
    "LV_THREE_SLEEP", "LV_TWO_LIVE", "LV_TWO_SLEEP", "STATIC_MAX",
    "engine_label", "current_port", "note_book", "binary_path",
    "static_eval", "candidates_for",
    "DIFFICULTY", "DIFFICULTY_NAMES", "GOMOCUP_LEVEL",
    "difficulty_name",
    "CUSTOM_LEVEL", "custom_config", "custom_defaults",
    "set_custom_config", "reset_custom_config",
    "VARIANTS",
]


# ---------------------------------------------------------------------------
# 2. 六档难度
# ---------------------------------------------------------------------------
#
# 重构前是三档（3/7/15 秒，深度上限 4/10/24）。C++ 把算力提了一个量级之后，
# 那三档会在同样的深度上**趋同** —— 用户看到的是"中级和高级走出一样的棋，但
# 高级要多等 8 秒"。所以这里刻意用「时间 + 深度上限 + VCF 预算」三者共同把
# 梯度压开，并扩到五档；后来又加了第 6 档「Gomocup」（详见那一档的注释）。
#
# **权威在 Python**：每次请求把这组参数随报文下发，C++ 侧不写死难度表。好处是
# 校准参数不必重编译，而且"难度"这个概念留在 UI 层 —— 与"PvP 时 AI 只是其中
# 一个玩家"的抽象一致。
#
# ⚠️ ``time`` / ``max_depth`` / ``vcf_budget`` / ``qply`` 是**外推值**（按实测
# 有效分支因子 b≈20、C++ 约 40× 加速折算），不是终值。编译后必须用
# ``tools/bench.py`` / ``tools/positions.py`` / ``tools/selfplay.py`` 实测回填。

DIFFICULTY = {
    # 新加的档，位置在原来三档之下。**偏置最强的一档**：它的容差带是 0，于是
    # 只在"分值完全相同"的着法之间重排，一分不牺牲。
    1: dict(name="入门", time=0.5, max_depth=2, vcf_budget=0.0, qply=2,
            enhance=False, proof_mode=0,
            bias=dict(attack=1.5, defence=0.5, tolerance=0.0)),
    # ---- 以下三档是**旧三档的原值平移**，一个数字都没动 ----
    #
    # 这里曾经改成过 `2: time=1.5, vcf_budget=0.0, qply=2`，是错的，而且错得
    # 不止"变弱"：`vcf_budget=0.0` **把初级档的 VCF 关了**，正是 README 里
    # 记着的那条已修复错误 —— "关掉之后初级既算不出自己的冲四链，也看不见
    # 对手的，那不是难度低，是失明"。用户一眼就看出来了（"初级和中级智能性
    # 有所降低"）。
    #
    # 教训：新增档位时可以另起一组参数，但**已有档位的数字只能平移或抬高，
    # 不能顺手重写**。重写时任何一项归零都会顺手删掉一个子系统，而删子系统
    # 从来不是"调低难度"该有的方式。
    #
    # `enhance=False` 不是"低档用不起增强"，而是**刻意留出的护栏**：不开增强时
    # C++ 的搜索路径与 Python 参考实现 `engine_local` 逐位同源，于是
    # `tools/positions.py --engine cpp --level 2` 与 `--engine local --level 1`
    # 必须给出**逐字相同**的着法与分值（实测：K10/−2410、G10/−2810、
    # H13/−9999995、M7/9999994…）。那条一致性是这套 C++ 移植正确性的唯一廉价
    # 检验，而增强一旦漏进低档它就没了 —— 用户要求的"不许降智"也就失去了
    # 机械保障。**不要把这两档的 enhance 打开。**
    #
    # ---- 进攻偏置（bias）：**试过、量过、撤了** ----
    #
    # 用户报"中级进攻欲望不强、一直很被动"。机械来路是清楚的：旧
    # `evaluate_board` 的末行是 `return ai_score - human_score * 0.85`，注释写着
    # 「减少AI对自身局面的过度悲观 / 配合进攻激励增强，让AI在均势时不再偏向纯
    # 防守」。Phase 3 为了 negamax 的零和性删掉了它（它让评估与"谁在评估"有关），
    # 于是新引擎在**风格**上比旧引擎更偏防守。所以试过把它以"根节点容差带"的
    # 形式迁回来（见 `engine_local._apply_bias` 与 `search.cpp` 的 `applyBias`）。
    #
    # **实测结论：这条迁不回来，它是纯粹的棋力倒退。** 同档自我对打（偏置开 vs
    # 偏置关、交替执黑、同一份开局集，台账见 `tools/PLAN_ENGINE.md` 的 B24）：
    #
    #   初级 20 局  带宽 3000 → 30%    带宽 0（纯同分重排）→ 30%    对称权重 → 35%
    #   初级  8 局  带宽 3000 → 25%
    #   中级  8 局  带宽 3000 → **0%（0—8）**
    #
    # 连"只在分值**完全相同**的一手之间重排"都输 6—14，这排除了"带宽给多了"
    # 这个解释。真因是**这个判据与搜索的判断相反**：任何成四的一手都把 `own`
    # 抬到约 100000，于是它压倒性地赢得重排；而在本档的深度（4—6）下"造一个
    # 对手随手应住的冲四"并不等于进展 —— 搜索看得见，粗粒度的棋型分看不见。
    # 旧引擎能用那个 0.85，是因为它的搜索是**围绕它建的**；在一个已经正确的
    # 零和搜索上再叠一层重排，只会把正确的结果改坏。
    #
    # 与 B23 同一条教训：**"更进取"和"更弱"必须先分开量了再谈**。用户的要求是
    # "不是降智"，所以这两档保持 `bias=None` —— 也就是保持搜索的原判。
    #
    # 入门档的 `bias` 是另一回事：它在本轮之前就存在，且是那一档**刻意的性格**
    # （"贪吃系数"，深度 2 的贪心），本轮不动它。它唯一的真实缺陷是 B23。
    2: dict(name="初级", time=3.0, max_depth=4, vcf_budget=0.3, qply=4,
            enhance=False, proof_mode=2, proof_time=2.0,
            proof_nodes=5_000_000, proof_full=0, bias=None),
    3: dict(name="中级", time=7.0, max_depth=10, vcf_budget=0.5, qply=8,
            enhance=False, proof_mode=2, proof_time=4.0,
            proof_nodes=10_000_000, proof_full=0, bias=None),
    # ---- 以下两档开启增强搜索 ----
    #
    # 增强 = LMR（只削减安静着法）+ 强制着法延伸 + 双路桶置换表 + 时间管理。
    # 时限**一分没涨**：15 s 与 20 s 是原值，所以层数的提升只可能来自算法。
    # 这是用户那句"要真的提升算法强度，不是把时限堆高"的直接落实。
    # ---- 初级及以上默认启用 VCT 证明搜索 ----
    #
    # 2026-12 的两份失败日志暴露了一个共同的失败形态：对手一手安静的活三布局
    # （M8 / E13）造出 VCT 级的长杀，主搜索在 4–10 层内看不见，等看见时已经
    # 挡不住。DFPN 的 VCT 模式在这两个局面上能证明出「对手必胜」：
    #
    #   白 H13 后（黑先）  4.4 万节点、约 1–2 秒    WIN
    #   白 G8  后（黑先）  24.6 万节点、约 5.8 秒  WIN
    #
    # 更早的决策点（白 K12 / F12 之后）也能证出，但需要 60–120 秒，只适合
    # Gomocup 档。因此第 2–6 档按预算给不同的 proof_time：初级/中级大概率在
    # 预算内拿不到证明（3 s / 7 s 的证明上限只有 ~1.3 s / ~3 s），但保持开启，
    # 能接住的近节点就接；高级/宗师/Gomocup 才装得下 5 s 级的证明。
    #
    # ⚠️ 证明搜索开启后，``enhanced == 0`` 的 C++↔Python 逐字一致只在
    # ``proof_mode = 0`` 时成立。``tools/positions.py`` 那条护栏必须显式关掉
    # 证明搜索再比，不能直接拿 ``_cfg_for(2)`` 的结果对拍。
    4: dict(name="高级", time=15.0, max_depth=24, vcf_budget=1.5, qply=10,
            enhance=True, proof_mode=2, proof_time=6.0, proof_nodes=5_000_000,
            proof_full=1, bias=None),
    # 宗师：全火力。**它的棋力要靠算法改进挣，不靠把时间堆到 20 秒** ——
    # 实测过堆时间这条路：预算 6.5s→14.5s 只多 1 层，15s→20s 在宽局面上
    # 0 层，B4 上古与宗师给出逐字相同的着法与分值。当前算法在约 6 层饱和，
    # 所以这一档的真正上限由搜索能到多深决定 —— 兑现它的就是这一档的
    # `enhance=True`（见 `cpp/src/search.cpp` 的 LMR 段与延伸段）。
    5: dict(name="宗师", time=20.0, max_depth=24, vcf_budget=3.0, qply=12,
            enhance=True, proof_mode=2, proof_time=8.0, proof_nodes=20_000_000,
            proof_full=1, bias=None),
    # Gomocup：**长考档**，为 2027 年参加 Gomocup 做铺垫，同时也是项目本身的一次
    # 算力压榨。单手上限取该赛事的决赛圈口径（300 秒一手 / 1000 秒一局）。
    #
    # 这一档与前面五档有一个结构性差别：**它是唯一一个缓冲按绝对秒数给的档**。
    # 前五档的余量是比例（`cpp/src/constants.h` 的 `RESERVE = 0.15`），20 秒下
    # 留 3 秒；同样的比例套到 300 秒上要留 45 秒，而 300 秒的盘外开销并不随
    # 预算增长（回传一个 JSON、UI 落一手棋，都是毫秒级）。所以这里给
    # `reserve_sec=20.0`，报文里多一个 `reserve_sec` 键，C++ 侧就按绝对秒数扣。
    # `reserve_sec` **只在这一档出现**：其余五档不下发这个键，报文逐字节与从前
    # 相同，`tools/positions.py` 上"低档与 Python 参考引擎逐字同着"那条护栏
    # 因此不受影响。
    #
    # `max_depth=40` 是这一档**最要紧的一个数**。宗师的上限 24 是从旧三档继承来
    # 的，20 秒下从来没有撞到过；但 300 秒是 20 秒的 15 倍，迭代加深的循环上界
    # （`cpp/src/search.cpp` 里 `for depth = 1..cfg.maxDepth`）就成了唯一可能
    # 白扔预算的地方。40 留了安全余量：`extend` 的强制着法延伸会让实际 ply 超过
    # 循环深度，而杀手着法表是按 `MAX_PLY + 2` 开的下标（`MAX_PLY = 64`）。
    #
    # `vcf_budget` 3.0 → 30.0、`qply` 12 → 16：VCF 是主搜索**之前**的独立快通道，
    # 300 秒里给它 3 秒等于没给。
    #
    # ⚠️ **这一档的棋力提升幅度要实测，不许假设。** 宗师那一段注释里已经量过：
    # 这台引擎对时间的响应是"每翻一倍约多 1 层"，而且"15 s→20 s 在宽局面上
    # 0 层"。300 秒是 20 秒的 15 倍，按那个斜率乐观估计也只多 3—4 层。**如果实测
    # 下来深度在预算远未用尽时就停住，问题在算法不在时钟** —— 那时要动的是
    # 着法排序与剪枝，不是把这一档的数字再堆高。
    6: dict(name="Gomocup", time=300.0, max_depth=40, vcf_budget=30.0,
            qply=16, enhance=True, proof_mode=2, proof_time=120.0,
            proof_nodes=100_000_000, proof_full=1, bias=None,
            reserve_sec=20.0),
}

#: 档位 → 中文名。UI 的难度卡与面板读数都用它，避免"3 级"这种脱离语境的编号。
DIFFICULTY_NAMES = {k: v["name"] for k, v in DIFFICULTY.items()}

#: 「Gomocup」档的档位号 —— 出厂预设里最强的那一档。
#:
#: 它比其余五档多两样东西，界面与测试都**按号认它**，不按名字比字符串：
#: 一个绝对秒数的余量 ``reserve_sec``（见那一档的注释），以及难度卡上一条
#: 说明"这一档是什么"的副标题（``main.py``）。
#:
#: 写死 6 而不用 ``max(DIFFICULTY)``：这个号与「最强」不是同一件事 —— 以后
#: 再加一档更长的，Gomocup 仍然是 6。真加了档要回头想的就是"界面还认不认得出
#: 它"，而按号认的写法会让那一刻**看得见**（这条断言先炸）。
GOMOCUP_LEVEL = 6
assert GOMOCUP_LEVEL in DIFFICULTY, "GOMOCUP_LEVEL 必须指向表里真实存在的一档"

#: 本地兜底引擎的最强档（``engine_local.DIFFICULTY`` 保持三档不变 ——
#: ``tests/test_vcf.py`` 会在运行期改 ``DIFFICULTY[3]['vcf_budget']`` 并期望生效，
#: 那条测试指向本地引擎，扩表会把它改成另一件事）。
#:
#: 降级时 4/5 两档就落在这里：``engine_local._search`` 用
#: ``DIFFICULTY.get(level) or DIFFICULTY[max(DIFFICULTY)]``，超出本表就取最强
#: 那档 —— **降级应当降成"慢但强"，不是"少搜几层"**。下面这条断言保证
#: "最强档"确实等于 ``_LOCAL_MAX_LEVEL``：表里若有空洞（比如只有 1、3 两档），
#: `max()` 仍会给出 3 而 `get(2)` 会落空 —— 那正是这条断言要挡的形态。
_LOCAL_MAX_LEVEL = max(_local.DIFFICULTY)
assert set(_local.DIFFICULTY) == set(range(1, _LOCAL_MAX_LEVEL + 1)), \
    "engine_local.DIFFICULTY 的档位编号必须连续：%r" % (sorted(_local.DIFFICULTY),)


def _local_max_time(mod) -> float:
    """本地引擎模块最高档的时限（秒）—— 本地真正会去吃的那个上限。

    用作"回退时最多给它多少时间"的天花板（见 ``analyze`` 的降级分支）。取**表里
    的值**而不是写死一个数：本地引擎加档时这里跟着走，不会留下一个没人记得的
    魔数。``mod`` 而不是模块级常量，是因为无禁手与禁手是**两份**本地引擎。
    """
    return max(mod.DIFFICULTY[k]["time"] for k in mod.DIFFICULTY)

#: 只用于注释里说明"余量由谁扣"。**不要再拿它去乘下发的参数。**
#:
#: 这里踩过一次坑，记下来：以为"本地引擎的硬截止是 ``limit * (1 - RESERVE)``，
#: 所以下发前先把余量扣掉，两边墙钟就一致了"——错。**扣余量是引擎自己的事**：
#: C++ 侧 ``search.cpp`` 的 ``deadline_ = t0 + cfg.timeLimit * (1.0 - RESERVE)``
#: 与 ``engine_local.py:1716`` 逐字同义。在下发前再乘一次，余量就被扣了两遍，
#: 每档实际只拿到名义时间的 ``0.85² ≈ 72%``。
#:
#: 症状很好认但要先想到：高级档名义 9 s、实测墙钟稳定在 6544 ms（= 9 × 0.727），
#: 宗师档名义 20 s、实测 14492 ms（= 20 × 0.725）。**两个不同的档位扣出同一个
#: 系数**，说明多出来的那一次折算与档位无关 —— 它在下发路径上，不在引擎里。
#:
#: 同理 **VCF 预算不扣余量**：两侧都是 ``vcf_phase_deadline = t0 + vcf_budget``
#: 原样使用（``search.cpp:622`` / ``engine_local.py:1746``），它本身就是一段
#: 独立的、远小于主预算的时间。
_RESERVE = _local.RESERVE  # 仅作文档锚点，见上


# ---------------------------------------------------------------------------
# 2b. 自定义难度（难度页的最后一张卡）
# ---------------------------------------------------------------------------
#
# 用户在难度页上多了一个「自定义」：时限 / 深度上限 / VCF 预算 / 静止搜索层数 /
# 增强搜索，五项自己调。它**不是** ``DIFFICULTY`` 里的一档，而是一个哨兵档位号
# 加一份可注入的配置。
#
# 为什么不干脆往 ``DIFFICULTY`` 里加一档：那张表被一堆地方当作"**出厂的预设档**"
# 来读 —— ``sorted(DIFFICULTY)``（难度页与复盘页的卡片循环）、
# ``max(DIFFICULTY)``（非法档位的回退目标）、``tools/bench.py`` 与
# ``tools/ui_e2e.py`` 的档位遍历。塞进去会连带惊动它们，其中最硬的两处是
# ``main.py`` 里 ``assert len(tones) == len(levels)`` 与难度卡配色表。
#
# 但真正决定性的理由是**它与预设档不是一类东西**：预设档是「一个固定强度」，
# 用户点一下就开局；「自定义」是一份**要现填参数**的配置。在复盘强度页上，
# 每一张卡的含义是"用这一档重算这盘棋" —— 在那里摆一张「自定义」等于让用户
# 只想换个强度、却先面对一个要填五个参数的弹窗。所以它只出现在难度页。
#
# 哨兵方案让上面这些一个字都不用改：``DIFFICULTY`` 只装预设档，
# 「自定义」只出现在难度页；自定义局的复盘**直接跳过强度页**用本局快照跑。
#
# **编号曾经是 6，加了「Gomocup」之后挪到 7。** 挪动它要小心的是"有没有东西把
# 这个数字存下去了"：答案是没有 —— 落盘的只有自定义那份配置的 JSON
# （``main.py`` 的 ``_SETTINGS_CUSTOM_KEY``），键里不含档位号；`gamekunnan`
# 只在内存里活一局。卡的编号标签（"06"/"07"）是从这里现算的。
#
# **两份引擎的支持面不同，界面必须如实说。** ``time`` / ``max_depth`` /
# ``vcf_budget`` / ``qply`` 两项引擎都读；``enhance``（LMR + 强制着法延伸）
# **只有 C++ 有** —— ``engine_local`` 里根本没有这条路。而且降级到本地时
# ``ai_move`` 的回退分支压根不转发 cfg，本地按自己的档位表跑最强档，
# 所以**自定义参数在回退时几乎全部不生效**（唯一的例外是复盘：
# ``analyze`` 的回退分支显式传了 ``time_limit``，且被钳在本地引擎自己的最高档
# —— 15 秒，见那里）。
CUSTOM_LEVEL = 7

#: 自定义档的出厂值。取**宗师（5）的原值** —— 自定义是"往上调"的入口，
#: 默认不该比预设最强档还弱；关掉 ``enhance`` 就自然落到「高级」附近。
#:
#: ``bias`` 固定 ``None``，**不做成选项**：它在表里只为入门档存在，而且实测过
#: 它是纯棋力倒退（同档自我对打，中级 0 胜 8 负，连"只在分值完全相同的手之间
#: 重排"都输 6—14，见 ``DIFFICULTY`` 里 B24 那段注释）。把它做成旋钮，等于请
#: 用户亲手把 AI 调坏。
_CUSTOM_DEFAULT = dict(name="自定义", time=20.0, max_depth=24,
                       vcf_budget=3.0, qply=12, enhance=True,
                       proof_mode=2, proof_time=8.0,
                       proof_nodes=20_000_000, proof_full=True, bias=None)

_CUSTOM_CFG = dict(_CUSTOM_DEFAULT)


def custom_config() -> dict:
    """自定义档当前的那份配置。**返回副本** —— 调用方改它不该改到引擎。"""
    return dict(_CUSTOM_CFG)


def custom_defaults() -> dict:
    """出厂值。给界面上的「恢复默认」用 —— 它要的是**出厂**值，不是当前值。"""
    return dict(_CUSTOM_DEFAULT)


def set_custom_config(cfg: dict) -> None:
    """设自定义档配置。未知键忽略，缺失键沿用出厂值。

    **整只重绑定**而不是原地 ``update``：只改几个键的话，上一次改过的其余键会
    悄悄留下来，"下次打开时回显的就是我上次设的"这句话就不成立了。
    """
    merged = dict(_CUSTOM_DEFAULT)
    for k in _CUSTOM_DEFAULT:
        if k in cfg and cfg[k] is not None:
            merged[k] = cfg[k]
    merged["name"] = _CUSTOM_DEFAULT["name"]
    merged["bias"] = None
    global _CUSTOM_CFG
    _CUSTOM_CFG = merged


def reset_custom_config() -> None:
    """恢复出厂值。"""
    global _CUSTOM_CFG
    _CUSTOM_CFG = dict(_CUSTOM_DEFAULT)


def binary_path(variant: str = "free", size: int = 19):
    """该变体、该尺寸的 C++ 可执行文件路径；找不到则返回 ``None``。

    给日志与手工排查用。它答的是"**能不能**走 C++"，不是"这次实际用了谁" ——
    后者要等第一次搜索之后才有答案（见 ``engine_label``）。两者刻意分开：在
    开局那一刻，"这次用谁"这个问题在物理上还没有答案。

    ``variant`` 必须跟着本局规则走：禁手局要找的是 ``gomoku_engine_ban``，而
    两个可执行文件**各自独立存在**。按默认值问一遍，禁手局的日志会写上一份
    与本局无关的文件的路径 —— 它存在的意义正是"事后唯一说得清现场"。
    """
    return config.find_binary(variant, size)


def difficulty_name(level: int) -> str:
    """档位 → 名称；非法档位回退到最高档的名字（与引擎的取档语义一致）。

    ``CUSTOM_LEVEL`` 不在 ``DIFFICULTY_NAMES`` 里，必须显式接住 —— 否则会落到
    回退分支去，日志与面板上都会把自定义局写成「宗师」。
    """
    if level == CUSTOM_LEVEL:
        return _CUSTOM_DEFAULT["name"]
    return DIFFICULTY_NAMES.get(level, DIFFICULTY_NAMES[max(DIFFICULTY)])


def _cfg_for(level: int) -> dict:
    """取档位参数。非法档位回退到最高档 —— 与 ``engine_local`` 的取档语义一致。

    ``main.py`` 的档位来自难度卡，正常范围内；这条回退是给"存档里存着旧版本
    的档位号"这类情况兜底，**不抛异常**：抛出去会让 AIWorker 报 AI异常，
    用户看到的是"不能下棋"，而正确答案是"下一档最强的"。

    哨兵档必须在 ``.get`` **之前**接住：``CUSTOM_LEVEL=7`` 不在表里，落到
    `.get` 就会静默变成"宗师"，那正是自定义这个功能最不该有的失败方式。
    """
    if level == CUSTOM_LEVEL:
        return custom_config()
    return DIFFICULTY.get(level, DIFFICULTY[max(DIFFICULTY)])


def _cfg_with_book(cfg: dict, level, variant: str) -> dict:
    """给配置补上 ``book``：中级（3）及以上、无禁手变体才下发。

    低档与禁手变体拿到的仍是原对象（不复制、不加键），报文逐字节保持原样。
    官方开局线是按无禁手口径公布的，套到 RIF 禁手上可能让黑方走出禁手，所以
    C++ 的 ban 二进制也一律忽略这个键 —— 两边收口在同一条规则上。

    对局（``compute``）与复盘（``analyze``）共用这一个函数：复盘路径上
    C++ 不会查书（``outRoot != nullptr``），带着这个键只是为了守住"两份配置
    逐字段相同"的既有不变量，不是一个会生效的开关。
    """
    if variant == "free" and int(level) >= 3:
        return dict(cfg, book=1)
    return cfg


# ---------------------------------------------------------------------------
# 3. 引擎状态指示
# ---------------------------------------------------------------------------

#: 两种规则变体。**顺序有意义**：``free`` 在前，它是默认值、也是"没选过规则"
#: 时该落到的那个（既有存档与工具都按无禁手跑）。
#:
#: 变体是**并列的两套引擎**，不是一个引擎的开关：各自一份可执行文件、各自一个
#: 端口池、各自一套本地回退实现。名字取自 RIF 规则文档对"禁手"的叫法（foul /
#: forbidden），但这里用 ``ban`` 是因为 ``ban_rules`` 已经是全项目对这件事的
#: 唯一称呼。
VARIANTS = ("free", "ban")

#: UI 面板上那一行显示什么。由玩家层在每次**搜索**之后更新 —— 它记录的是
#: "上一次搜索实际用的是谁"，而不是"谁能用"。写它的是 AI 子线程，读它的是
#: UI 线程：一个字符串的赋值在 CPython 里是原子的，不需要锁。
#:
#: 初值是 ``None`` 而不是 ``"local"``：**"还没搜过"与"降级了"是两件事。**
#: 一局棋在第一次搜索发生之前，这个问题在物理上没有答案，此时报"Python
#: (本地)"会让用户以为已经降级 —— 而实际上 C++ 完全正常。
#:
#: **按变体分治。** 一局无禁手棋与一局禁手棋各自有自己那台"上次用了谁"——
#: 它们连的甚至不是同一个服务端（见 `_CLIENT` / `_CLIENT_BAN`）。共用一个
#: 全局量会让面板在禁手局里报出上一个无禁手局的状态。
_ENGINE_ACTIVE = {"free": None, "ban": None}

#: 每个变体**最近一次**实际用过的棋盘尺寸。`current_port` 靠它找到该读哪条
#: 连接 —— 一局 15×15 的棋不该去问 19×19 的客户端要端口。由 `_client()` 在
#: 每次取连接时更新；初值 19 与旧行为一致。
_LAST_SIZE = {"free": 19, "ban": 19}

#: ``"book"`` 是**开局库**：那一手是查表得来的，既没进过搜索、也没走过 TCP。
#: 标成 ``C++`` 或 ``Python (本地)`` 都是假话 —— 而这两个当中的一个恰好是
#: 用户最需要区分的（"是不是降级了"），拿它去盖住一次查表会让面板失去意义。
#:
#: 禁手那两个标签多带一个后缀：面板上"C++"与"C++ (禁手)"必须能分开看 ——
#: 同一台机器上两份构建产物、两个端口池，用户没有别的办法分辨这一手是谁算的。
#:
#: ``"book"`` 那一格在两个变体里**文字不同**，因为它们说的不是同一件事：
#: 无禁手下是查开局库，禁手下是"空盘走天元"这条固定规则（禁手引擎里开局库
#: 整体是关的，见 ``LocalAIPlayer.ai_move``）。同键不同文，是因为"这一手不是
#: 搜索来的"这个状态是共用的，而它具体是什么，只有变体知道。
_LABELS = {
    "free": {"cpp": "C++", "local": "Python (本地)", "book": "开局库"},
    "ban": {"cpp": "C++ (禁手)", "local": "Python (本地·禁手)",
            "book": "开局规则"},
}

#: 还没发生过搜索时的占位符。留着这个状态而不是猜一个答案。
_UNKNOWN = "—"


def current_port(variant: str = "free", size=None):
    """当前这条 TCP 连接用的服务端端口；**没有连接时返回 ``None``**。

    与 `engine_label` 一样**不探测**：只读已经建立的那条连接。连接是惰性的
    （第一次真正的远程搜索才建立），所以开局头几手这里必然是 ``None`` ——
    那一刻确实还没有端口，报一个"还在池子里"的号就是编。

    ``size=None`` 取该变体最近用过的尺寸（见 ``_LAST_SIZE``）；调用方在
    一局进行中显式传 ``self.board_size`` 更稳。
    """
    variant = config.variant_of(variant)
    if size is None:
        size = _LAST_SIZE[variant]
    sock = _client(variant, size)._sock
    if sock is None:
        return None
    try:
        return sock.getpeername()[1]
    except OSError:
        return None


def engine_label(variant: str = "free") -> str:
    """该变体当前引擎的显示名。UI 用它渲染面板上的"引擎"一行。

    **不做探测。** 这里不主动去连服务端 —— 那会在 UI 主线程上引入一次可能
    超时的网络调用，而这一行只是给用户一个提示。真实状态由 ``ai_move`` 在
    后台线程里更新，UI 下一帧刷新时自然读到新值。
    """
    return _LABELS[config.variant_of(variant)].get(
        _ENGINE_ACTIVE[config.variant_of(variant)], _UNKNOWN)


def note_book(variant: str = "free") -> None:
    """把面板上那一行标成「开局库」。

    **给 `main.py` 的 AI 先手第一着用**：那一手由 `opening_move` 直接给出
    （见 `_ai_first_move`），根本不经过 `ai_move`，所以自动更新指示器的那条路
    在这里是断的。它同样是查表、同样没走过 TCP，因此和 `ai_move` 里那两条
    开局库分支报同一个值。
    """
    _note("book", variant=variant)


def _note(active: str, exc: BaseException = None, variant: str = "free") -> None:
    """切换指示器；失败时在 stderr 上留一行**限流**的原因。

    限流不是洁癖：降级之后每一步都会失败一次，一局 40 手就是 40 行 —— 而
    它们说的是同一件事。只报第一次，之后静音，用户想看细节时看第一次就够。
    """
    key = config.variant_of(variant)
    if active != _ENGINE_ACTIVE[key]:
        if active == "local" and exc is not None:
            _warn_once(f"[引擎] 降级到本地 Python 引擎：{type(exc).__name__}: {exc}")
        _ENGINE_ACTIVE[key] = active


_warned = False


def _warn_once(msg: str) -> None:
    global _warned
    if _warned:
        return
    _warned = True
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# 4. 服务端连接
# ---------------------------------------------------------------------------


class _RemoteError(RuntimeError):
    """"这次远程请求用不了"的统一出口。

    调用方只需要知道"退回去用本地引擎"，不需要区分是连接被拒、报文不合法
    还是超时 —— 三者的处置完全相同，为它们各写一条 ``except`` 只会让降级
    路径出现三种略有差异的行为。
    """


def _port_candidates(variant: str = "free", size: int = 19) -> list:
    """按顺序给出该变体的候选端口：显式覆盖（``config.PORT``）**或**端口池 —— 二者互斥。

    * **设了 ``config.PORT``** —— 调用方（``tools/ab_enhance.py``、
      ``tools/build_book.py``、测试）要的是"一个**独享**的服务端"。所以只给
      这一个，池子**不能**跟上来兜底：A/B 的两条臂各要一个互不相同的服务端，
      一旦某一臂被挤进池子，两条臂就可能共用同一个服务端与同一块置换表 ——
      而它们一个是 ``enhanced=0``、一个是 ``enhanced=1``，索引几何都不同
      （见 ``cpp/src/search.cpp`` 的 ``lookup``），共用会把结论系统性地拉向
      "打平"。独享端口被外人占了就退到内核端口（见 ``_free_port``），
      仍然不去碰池子。
    * **没设** —— 这就是应用自己的路径：按 ``PORT_POOL`` 的顺序逐个试。

    两种模式都不做去重之外的加工：池子里 15 个都是写死的常量，没有随机数，
    因此"这一次用的端口"在下一次运行时仍然会被先试到。

    **池子按变体分开**（``config.VARIANT_PORT_POOL``）。禁手引擎与无禁手引擎
    是两个独立进程、两块置换表，共用一个池的实际后果是同机器上开两个窗口
    （一个禁手一个无禁手）会互抢端口 —— 详见 ``config.PORT_POOL_BAN`` 的注释。
    ``config.PORT`` 的显式覆盖**不分变体**：它服务的是测试与工具，那些调用方
    一次只关心一个变体，给它们两个端口只是多一个要填的参数。
    """
    if config.PORT:
        return [int(config.PORT)]
    return list(config.port_pool(config.variant_of(variant), size))


def _connect_to(port):
    """连 ``port``；没人在监听（或连不上）返回 ``None``。

    **"连得上"只说明有人在监听，不说明那是我们的引擎** —— 判断在调用方，
    它必须再过一次 hello 校验。
    """
    try:
        return socket.create_connection((config.HOST, port),
                                        config.CONNECT_TIMEOUT)
    except OSError:
        return None


def _port_is_free(port) -> bool:
    """``port`` 现在能不能被我们 bind（也就是"没被占、也没被挡"）。

    用 ``SO_REUSEADDR`` 探测，**和 C++ 服务端 (``tcp_server.cpp``) 一致** ——
    服务端就是这么 bind 的，所以"它能绑上"才是这一格能否使用的正确判据；
    不带这个选项会把"端口还留着几条 TIME_WAIT 连接"误判成被占用。

    绑定成功立刻关掉。这里必然存在一个"关掉到服务端 bind 之间"的窗口，但那
    只是竞态，`_spawn_and_wait` 会兜住它（bind 失败 → 服务端启动即退出 →
    报错 → 换下一格）。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((config.HOST, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _free_port() -> int:
    """让内核给一个当前空闲的端口号。

    **只在端口池 15 个全部不可用时才用到**（见 `_ServerClient._connect`），
    所以它不参与"端口可预测"那条设计 —— 代价是这一层拉起的服务端，下一次
    运行认不出来。

    bind 到 0 再读回端口，然后**立刻关掉**。也**不能**把这个 socket 留着给
    服务端复用：服务端是另一个进程。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((config.HOST, 0))
        return s.getsockname()[1]
    finally:
        s.close()


class _ServerClient:
    """到 C++ 服务端的一条长连接。

    **线程模型**：``ai_move`` 在 ``AIWorker`` 子线程里跑；在此之外还会碰它的
    有取消 watcher（**只写** ``cancel``）与 ``atexit``（写 ``shutdown``）。
    所以规矩是：

    * 所有写都在 ``_write_mu`` 之下**逐行**发出，行与行不会交错；
    * **读永远只有一个线程**（发起请求的那条）。watcher 不读 —— 并发读会让
      两条请求互相偷对方的响应，而这里的协议是严格的"一请求一响应"配对。
    * 连接与重建在 ``_conn_mu`` 之下串行，避免两步棋同时拉起两个服务端。

    连接在**每次请求内自愈**：``_request`` 失败一次就丢掉连接、重连、再试
    一次，仍失败才向上抛。这一步是必要的：服务端可能被上一次运行的残留进程
    占着、也可能被另一个窗口顶掉（C++ 侧"最后连接的客户端胜出"）。

    **一个实例只认一个变体**（``"free"`` / ``"ban"``）。变体决定了三件事：
    拉哪个可执行文件、试哪个端口池、hello 里必须回哪个 ``rules``。它们是一个
    整体 —— 拆成三个可分别设置的参数就能拼出"用禁手的端口去连无禁手的引擎"
    这种半对半的错配（见 ``config.VARIANT_BINARY_STEM``）。
    """

    def __init__(self, variant: str = "free", size: int = 19) -> None:
        self._variant = config.variant_of(variant)
        self._size = config.board_size_of(size)
        self._sock = None
        self._proc = None
        self._desc = ""            # 已连上的服务端版本信息，供日志/排查
        self.book_entries = 0      # 开局书条目数（hello 自报，老引擎为 0）
        self.book_lines = 0
        self._needs_reset = False
        self._write_mu = threading.Lock()
        self._conn_mu = threading.Lock()
        self._read_buf = b""

    # ---- 生命周期 ----

    @property
    def variant(self) -> str:
        """本连接认的变体（``"free"`` / ``"ban"``）。只读 —— 建连之后它就是
        这个实例的身份，改它等于换一台服务端。"""
        return self._variant

    @property
    def size(self) -> int:
        """本连接认的棋盘尺寸（9/13/15/19）。与变体一样是身份的一部分。"""
        return self._size

    def mark_reset_needed(self) -> None:
        """请求下一次搜索前先清空服务端的跨局面状态。**不发送、不阻塞。**"""
        self._needs_reset = True

    def shutdown(self) -> None:
        """尽力让服务端退出。``atexit`` 调的，**绝不抛异常**。

        先 ``shutdown`` 报文（服务端会置标志、等自己收尾、再正常退出），
        超时未退就 ``terminate``。为什么不直接杀：服务端在写响应写一半时被
        杀，对端（可能是另一个还活着的窗口）会读到坏 JSON。
        """
        proc = self._proc
        sock = self._sock
        self._sock = None
        self._proc = None
        if sock is not None:
            try:
                self._send_on(sock, {"type": "shutdown"})
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        if proc is None:
            return
        try:
            proc.wait(timeout=config.SHUTDOWN_TIMEOUT)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # ---- 连接 ----

    def _connect(self):
        """建立连接并完成 ``hello`` 校验。**调用方必须持有 ``_conn_mu``。**

        返回已连接的 socket。任何一步失败都抛 ``_RemoteError``。
        """
        # ① 端口池逐个试（顺序见 config.PORT_POOL）。每个端口都是"先看有没有
        #    人在监听，再决定是复用还是自己拉"，见 `_try_port`。
        for port in _port_candidates(self._variant, self._size):
            sock = self._try_port(port)
            if sock is not None:
                return sock

        if not config.AUTOSTART:
            raise _RemoteError("没有可用的服务端，且已禁用自动拉起")

        # ② 池子里 15 个**全部不可用**（都被人占着、或都拉不起来）：退回
        #    "让内核给一个空闲端口"。这一层没有确定的端口号，所以它只能排在
        #    池子后面 —— 池子的价值正是"端口可预测"，让下一次运行的自己能把
        #    上一次的残留服务端认出来复用。
        for _ in range(3):
            sock = self._try_port(_free_port())
            if sock is not None:
                return sock
        raise _RemoteError("端口池与内核分配的端口都拿不到可用的服务端")

    def _try_port(self, port):
        """在 ``port`` 上拿到一条**通过 hello 校验**的连接；拿不到返回 ``None``。

        顺序是"先看有没有人在监听":

        * **有人在监听** —— 握手过了就复用它（另一个窗口拉起的服务端、上一次
          运行留下的残留进程，都属于这一种）；握手不过说明**占着这个端口的
          东西不是我们的引擎**（实测是一份旧版本程序：它的引擎叫
          ``gomoku_server``、不认识 ``hello``，会回一个 ``type=error`` 的
          "未知消息类型"），这时换下一个端口，**绝不就此退回 Python** ——
          那等于整块丢掉 C++ 引擎（慢 20~30 倍、层数还少），而"端口被占了"
          这件事用户在界面上既看不见也想不到。
        * **没人在监听** —— 先确认端口没被阻塞（`_port_is_free`），再在上面
          拉起自己的服务端。拉起失败（刚好被别人抢走、被防火墙挡、可执行
          文件缺失）同样换下一个。

        **每一步都必须过 hello 校验，不能只看"连得上"。** `_spawn_and_wait`
        的就绪判据是"端口能被连上"，而在"我们的服务端 bind 失败"之后，第一个
        能被连上的是**占着那个端口的那个人** —— 只看连得上，就会把别人的
        服务端当成自己的。
        """
        sock = _connect_to(port)
        if sock is not None:
            return self._verified(sock)

        if not config.AUTOSTART:
            return None
        if not _port_is_free(port):
            return None                 # 被占/被挡，不值得再试这一格

        try:
            sock, proc = self._spawn_and_wait(port)
        except _RemoteError:
            return None
        ok = self._verified(sock)
        if ok is None:
            if proc.poll() is None:
                _kill(proc)             # 拉起来的不是我们的引擎，收拾掉
            return None
        self._proc = proc
        return ok

    def _verified(self, sock):
        """过 hello 校验并把它登记成当前连接；不是我们的引擎则关掉、返回 None。"""
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._handshake(sock)
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            return None
        self._sock = sock
        self._read_buf = b""
        return sock

    def _spawn_and_wait(self, port):
        """在 ``port`` 上拉起服务端并等它 bind 成功。返回 ``(sock, proc)``。

        ``proc`` 交还给调用方、不在这里记进 ``self._proc``：连上之后还要过
        hello 校验，校验不过的那一份要由调用方收拾掉，也不该让 ``atexit``
        的 ``shutdown`` 以后还惦记着它。
        """
        path = config.find_binary(self._variant, self._size)
        if path is None:
            raise _RemoteError(
                "找不到 %s（先跑 cmake --build cpp/build）"
                % config.binary_name(self._variant, self._size))
        try:
            proc = subprocess.Popen(
                [path, "--host", config.HOST, "--port", str(port)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                # 独立进程组：退出时只杀我们自己拉起的这一个，不波及父进程。
                close_fds=True,
                # **Windows 上不能让引擎带控制台启动。** 引擎是控制台子系统程序，
                # 而这里是 GUI 进程（PyInstaller `--windowed`）—— 控制台程序被
                # 非控制台父进程拉起时，Windows 会**新开一个控制台窗口**给子进程，
                # 屏幕上就多出一个全黑、标题是 exe 全路径的框，关掉它还会连带
                # 杀掉引擎。`CREATE_NO_WINDOW` 让它不带控制台启动。
                #
                # 日志一条不少：stdout / stderr 本来就是管道，跟有没有控制台无关。
                # POSIX 没有这个常量，`getattr` 兜底成 0（传 0 就是"不加任何
                # flag"，与改动前逐字相同）。
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise _RemoteError("拉起 %s 失败: %s" % (path, exc))

        # 就绪判据用**轮询端口**而不是读 stdout 的第一行：读管道会阻塞，
        # 而"能被连上"正好等于"已经 bind 完成"，服务端也是在 bind 之后、
        # accept 之前才打印 ready 的。轮询顺带覆盖了"进程启动即退出"这一
        # 情形 —— 那条路径上我们能从 stderr 拿到真实原因。
        deadline = time.monotonic() + config.START_TIMEOUT
        while True:
            if proc.poll() is not None:
                raise _RemoteError("引擎启动即退出（code=%s）%s"
                                   % (proc.returncode, _drain_stderr(proc)))
            try:
                sock = socket.create_connection((config.HOST, port),
                                                config.CONNECT_TIMEOUT)
            except OSError:
                if time.monotonic() >= deadline:
                    _kill(proc)
                    raise _RemoteError("引擎启动超时（%.1fs）"
                                       % config.START_TIMEOUT)
                time.sleep(0.02)
                continue
            return sock, proc

    def _handshake(self, sock) -> None:
        """``hello`` 校验：确认对面是同一套刻度、同一个棋盘、同一套规则。

        **这是唯一"宁可不连"的检查。** 分值刻度不一致时接上会静默污染右栏
        那两张图（``analysis.py`` 的胜率锚点直接钉在 ``STATIC_MAX`` 上），
        比慢一点糟得多；棋盘尺寸不一致更会直接算错。``rules`` 是同一类错误：
        接上另一套规则的引擎，它给出的着法在本局里可能是禁手 —— 静默、且
        恰好是用户开了禁手才想避免的那件事。
        """
        rep = self._exchange(sock, {"type": "hello"}, config.CONNECT_TIMEOUT)
        if rep.get("type") != "hello":
            raise _RemoteError("hello 的应答不是 hello: %r" % (rep.get("type"),))
        if rep.get("board_size") != self._size:
            raise _RemoteError("棋盘尺寸不一致: %r != %d"
                               % (rep.get("board_size"), self._size))
        # n_lines 是第二道尺寸校验：老引擎可能只回 board_size，此时不比对。
        n_lines = rep.get("n_lines")
        if n_lines is not None and int(n_lines) != 6 * self._size - 2:
            raise _RemoteError("线数不一致: %r != %d（尺寸对但表不对？）"
                               % (n_lines, 6 * self._size - 2))
        if rep.get("win_score") != _local.WIN_SCORE:
            raise _RemoteError("分值刻度不一致: WIN_SCORE %r != %d（接错程序？）"
                               % (rep.get("win_score"), _local.WIN_SCORE))
        if int(rep.get("static_max", 0)) != STATIC_MAX:
            raise _RemoteError("分值刻度不一致: STATIC_MAX %r != %d"
                               % (rep.get("static_max"), STATIC_MAX))
        # 老版引擎（无禁手那版在加 rules 之前）不回这个字段，此时 ``None``。
        # **只在它确实报了的时候才比** —— 否则会把一份能用的正常引擎拒掉，
        # 而那正是端口池/自愈机制存在的理由。禁手变体反过来：它必须自报
        # ``ban`` 才认，因为禁手是净新增的构建产物，没有"老版本"要兼容。
        rules = rep.get("rules")
        if rules is not None and rules != self._variant:
            raise _RemoteError("规则不一致: 服务端是 %r，本连接要 %r（接错引擎？）"
                               % (rules, self._variant))
        if rules is None and self._variant != "free":
            raise _RemoteError("服务端没有 rules 字段，不能用于 %r" % (self._variant,))
        self._desc = "%s v%s" % (
            config.binary_name(self._variant, self._size),
            rep.get("version", "?"))
        # 开局书覆盖量（老引擎没有这两个字段，按 0 读）。只用于排障与日志：
        # "为什么这一手没有秒下" 的答案常常就是这本书在这个尺寸上是空的。
        self.book_entries = int(rep.get("book_entries", 0) or 0)
        self.book_lines = int(rep.get("book_lines", 0) or 0)

    def _ensure(self):
        """返回可用连接；已连上的直接返回。**调用方不能持有 ``_conn_mu``。**"""
        with self._conn_mu:
            if self._sock is not None:
                return self._sock
            return self._connect()

    def _drop(self) -> None:
        """丢弃当前连接（对端已死/出错），下次请求会重连。"""
        with self._conn_mu:
            sock, self._sock = self._sock, None
            self._read_buf = b""
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    # ---- 收发 ----

    def _send_on(self, sock, obj) -> None:
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_mu:
            sock.sendall(line)

    def _send(self, obj) -> None:
        """在已连接的 socket 上写一行。watcher 线程也走这里。"""
        sock = self._sock
        if sock is None:
            return
        self._send_on(sock, obj)

    def _exchange(self, sock, obj, timeout):
        """写一行、读一行。**只有发起请求的线程可以调用。**"""
        self._read_buf = b""
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_mu:
            sock.sendall(line)
        return self._read(sock, timeout)

    def _read(self, sock, timeout):
        sock.settimeout(timeout)
        while True:
            pos = self._read_buf.find(b"\n")
            if pos >= 0:
                raw, self._read_buf = self._read_buf[:pos], self._read_buf[pos + 1:]
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    raise _RemoteError("应答不是合法 JSON: %s" % exc)
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                raise _RemoteError("等待应答超时（%.1fs）" % timeout)
            except OSError as exc:
                raise _RemoteError("读应答失败: %s" % exc)
            if not chunk:
                raise _RemoteError("服务端关闭了连接")
            self._read_buf += chunk

    # ---- 请求 ----

    def _request(self, obj, timeout) -> dict:
        """发一条请求并等它的应答。**失败会自动重连重试一次。**"""
        last = None
        for attempt in (0, 1):
            try:
                sock = self._ensure()
                if self._needs_reset:
                    # reset 必须排在 compute **之前**（服务端按 FIFO 处理队列）。
                    rep = self._exchange(sock, {"type": "reset"}, config.CONNECT_TIMEOUT)
                    if rep.get("type") != "ok":
                        raise _RemoteError("reset 的应答不是 ok: %r" % (rep.get("type"),))
                    self._needs_reset = False
                rep = self._exchange(sock, obj, timeout)
            except _RemoteError as exc:
                last = exc
                self._drop()
                if attempt == 1:
                    break
                continue
            kind = rep.get("type")
            if kind == "error":
                # 服务端明确拒绝了这条请求（棋盘不合法 / 没有合法着法…）。
                # 重连再试没有意义 —— 同样的报文会得到同样的拒绝。
                raise _RemoteError("服务端拒绝: %s" % rep.get("error"))
            return rep
        raise last if last is not None else _RemoteError("请求失败")

    def _search_request(self, kind, board, me, cfg):
        """拼一次搜索请求。``kind`` 是 ``"compute"`` 或 ``"analyze"``。

        **两种 type 的字段逐字相同**，只有 ``type`` 一个字之差。复盘强度必须与
        对局时同一套配置（同样的 bias_* / enhanced 条件下发），否则"用某一档复盘"
        这句话就没有确定的含义 —— 两处各写一份请求体，迟早会漂移。
        """
        req = {
            "type": kind,
            "board": _board_to_json(board),
            "player": int(me),
            # 原样下发 —— 余量与 VCF 预算的解释权都在引擎侧（见 `_RESERVE`）。
            "time_limit": max(0.01, float(cfg["time"])),
            "max_depth": int(cfg["max_depth"]),
            "vcf_budget": max(0.0, float(cfg["vcf_budget"])),
            "qply": int(cfg["qply"]),
            # 规则。**每条请求都带**，不只是握手时对一次：服务端可能被另一个
            # 窗口顶掉然后自愈重连（见 `_request` 的重试），而重连拿到的未必
            # 还是原来那一个。老版无禁手引擎忽略这个未知键（C++ 侧只按已知键
            # 取值，见 `readConfig`），所以下发它不会让任何可用引擎失配。
            "rules": self._variant,
        }
        # 非 19 才带尺寸：19 的报文必须逐字节与旧版相同（护栏依赖它），而
        # 小盘的 C++ 服务端本来就会按自己的 BOARD_SIZE 校验 board 的形状；
        # 这个字段是给将来的引擎一份显式证据，老引擎忽略未知键。
        if self._size != 19:
            req["board_size"] = self._size
        # 绝对秒数的缓冲（「Gomocup」档的 20 秒）。**只有带这个键的档位才下发。**
        # 前五档没有它，报文因此逐字节与从前相同 —— 那正是"低档与 `engine_local`
        # 逐字同着"那条护栏依赖的东西（见 `constants.h` 里 `RESERVE` 的注释）。
        # C++ 侧 `reserve_sec` 缺省是 0.0，含义是"沿用 RESERVE 比例"，所以老版
        # 引擎收到不带这个键的报文，行为的每一个 bit 都没变。
        if "reserve_sec" in cfg:
            req["reserve_sec"] = max(0.0, float(cfg["reserve_sec"]))

        bias = cfg.get("bias")
        if bias:
            req["bias_attack"] = float(bias["attack"])
            req["bias_defence"] = float(bias["defence"])
            req["bias_tolerance"] = float(bias["tolerance"])

        # 增强搜索（LMR + 强制着法延伸）。**只有高级/宗师下发**，其余档一个键
        # 都不发 —— C++ 侧这三个字段默认 0，于是不开增强时它的搜索路径与
        # `engine_local` 逐位同源。那条逐字一致是移植正确性的护栏，也是用户
        # 要求的"不许降智"的机械保障，见 `DIFFICULTY` 里 2/3 档的注释。
        #
        # `lmr` / `extend` 分开下发是为了能做 A/B 隔离测量：要分别量出削减与
        # 延伸各自的贡献，混成一个开关就只能得到一个总数。
        if cfg.get("enhance"):
            req["enhanced"] = 1
            req["lmr"] = 1
            req["extend"] = 1
        # Gomocup 开局书。**只在 compute 下发，analyze 永不查** —— 复盘要的是
        # 逐候选分值，书给不出，混进去会让"最优点"的来源不可解释。
        # C++ 侧默认 0，所以不发这个键的档位（1–2）报文逐字节不变。
        if kind == "compute" and cfg.get("book"):
            req["book"] = 1
        # DFPN 证明搜索。**出厂全部为 0，等于不下发** —— 老报文逐字节不变，
        # C++ 侧连证明线程都不起（见 search.h 的 `proofMode`）。只有在
        # `tools/ab_proof.py` 证明"同预算下更强"之后，才允许把某一档的
        # `proof_mode` 打开。
        #
        # **初/中两档必须永远保持 0。** 它们的 `enhance=False` 是 C++ 与
        # `engine_local` 逐字一致的护栏，而 Python 侧根本没有 DFPN —— 一旦
        # 下发，两边就不再是同一个搜索。计划里"VCT 只在 Gomocup 档开"的
        # 那条闸门，也在这里有机械保证。
        if kind == "compute" and cfg.get("proof_mode"):
            req["proof_mode"] = int(cfg["proof_mode"])
            if "proof_time" in cfg:
                req["proof_time"] = max(0.0, float(cfg["proof_time"]))
            if "proof_nodes" in cfg:
                req["proof_nodes"] = max(0, int(cfg["proof_nodes"]))
            if "proof_full" in cfg:
                req["proof_full"] = 1 if cfg["proof_full"] else 0
        return req

    def _run(self, req, cancel):
        """发一次请求。读超时 = 服务端的硬上限 + 余量。

        服务端的"硬"是真的硬（它在搜索循环里查截止时刻），所以这里超时基本等于
        "对面不是我们的程序"或"机器被压垮了"，两种情况都该降级而不是无限等。
        """
        timeout = req["time_limit"] + config.COMPUTE_SLACK + config.CONNECT_TIMEOUT
        stop = _start_cancel_watcher(self, cancel)
        try:
            return self._request(req, timeout)
        finally:
            if stop is not None:
                stop.set()

    def compute(self, board, me, cfg, cancel):
        """一次搜索。返回 ``(idx, info)``：``idx`` 是线性格索引，``info`` 是诊断字典。

        ``idx`` 单独返回而不塞进 ``info``：``info`` 是**跨进程契约**，它的键集合
        与 ``engine_local`` 的逐字对应，多一个 ``idx`` 就会让"两边 info 相等"
        这类比较（测试与 ``gamelog`` 都在做）无声地失败。
        """
        rep = self._run(self._search_request("compute", board, me, cfg), cancel)
        return int(rep.get("idx", -1)), _info_from_reply(rep)

    def analyze(self, board, me, cfg, cancel):
        """一次**逐候选**分析（战后复盘用）。返回 ``(idx, info, cands)``。

        ``cands`` 是 ``[(idx, val), ...]``，与 ``engine_local.analyze`` 同一个
        形状。它**不进 ``info``**：``info`` 的键集合是对外契约（见上面的
        ``compute``），塞一个只有这条路才有的键进去就会破坏它。

        老版 C++ 引擎不认 ``type:"analyze"``，会回一个 ``未知的 type`` 错误 →
        抛 ``_RemoteError`` → 调用方降级到本地分析。协议兼容方向是安全的，
        不用动握手字段。
        """
        rep = self._run(self._search_request("analyze", board, me, cfg), cancel)
        raw = rep.get("cands")
        cands = [] if not raw else [(int(d["i"]), int(d["v"])) for d in raw]
        return int(rep.get("idx", -1)), _info_from_reply(rep), cands

    def bancheck(self, board, player: int = 1):
        """问服务端要这个盘面上 ``player`` 的禁手点，返回 ``[(r, c), ...]``。

        **只读诊断，不搜索、不动置换表**（服务端就地应答，与 ``hello`` 同一
        路径）。它是"两侧同一套规则"的唯一机械证据：``ban_rules.py`` 与
        ``cpp/src/ban.h`` 是两份实现，靠 ``tests/test_ban_parity.py`` 在同一批
        局面上逐点比对。

        **无禁手版的服务端恒回空表**（``ban.h`` 在 free 编译下是空实现），所以
        这条只有在 ban 引擎上才问得出东西 —— 拿 free 的结果当"没有禁手点"读，
        是这个接口唯一会被用错的方式。
        """
        req = {"type": "bancheck", "board": _board_to_json(board),
               "player": int(player), "rules": self._variant}
        if self._size != 19:
            req["board_size"] = self._size
        rep = self._request(req, config.CONNECT_TIMEOUT)
        return [(int(rc[0]), int(rc[1])) for rc in rep.get("forbidden") or ()]


def _kill(proc) -> None:
    try:
        proc.kill()
        proc.wait(timeout=1.0)
    except Exception:
        pass


def _drain_stderr(proc) -> str:
    """进程已经退出时读它的 stderr（此时读不会阻塞）。"""
    try:
        data = proc.stderr.read()
    except Exception:
        return ""
    finally:
        for f in (proc.stdout, proc.stderr):
            try:
                f.close()
            except Exception:
                pass
    text = (data or b"").decode("utf-8", "replace").strip()
    return ("，stderr: " + text[-400:]) if text else ""


def _start_cancel_watcher(client, cancel):
    """协作式取消：``cancel`` 一置位就往同一条连接写一行 ``cancel``。

    返回一个 ``threading.Event``（置位即结束），``cancel`` 为 ``None`` 时返回
    ``None``。为什么必须是**独立线程**：主线程正阻塞在 ``recv`` 上等搜索结果，
    而取消必须同时发生 —— 让主线程自己轮询就等于要么放弃读、要么放弃取消。

    服务端收到 ``cancel`` 只置一个原子标志（**不进任务队列**），所以它能在
    搜索中途被看到。写与主线程的写共用 ``_write_mu``，行不会交错；服务端
    读线程按行解析，因此一条插进来的 ``cancel`` 不会破坏 ``compute`` 的配对。
    """
    if cancel is None:
        return None
    stop = threading.Event()

    def watch():
        while True:
            if cancel.is_set():
                try:
                    client._send({"type": "cancel"})
                except Exception:
                    pass
                return
            if stop.wait(config.CANCEL_POLL_INTERVAL):
                return

    threading.Thread(target=watch, name="gomoku-cancel", daemon=True).start()
    return stop


# ---------------------------------------------------------------------------
# 5. 报文 ↔ info 字典
# ---------------------------------------------------------------------------


def _board_to_json(board):
    """棋盘 → 嵌套 list。C++ 侧要求 19×19 的整数矩阵。

    ``main.py`` 的棋盘是 ndarray，``tools/`` 里有用 list 的，所以两条都要走。
    ``tolist()`` 出来的 Python int 正好就是 JSON 整数 —— **不能用 float**：
    C++ 侧 ``parseBoard`` 只接受数字格，但 float 会让 ``player`` 之类的整数
    比较在多一层浮点后变得不可预测。
    """
    tolist = getattr(board, "tolist", None)
    if tolist is not None:
        return tolist()
    return [list(row) for row in board]


def _info_from_reply(rep: dict) -> dict:
    """服务端应答 → ``info`` 字典。

    字段名**必须**与 ``engine_local`` 产出的逐字相同：``gamelog`` 按名字写日志
    （``best_val`` / ``actual_depth`` / ``time_ms``），``analysis.readout_line``
    读 ``depth`` / ``nodes`` / ``nps`` / ``time_ms``，``main.py`` 的两张图只认
    ``best_val``。服务端那边叫 ``score``（"搜索分"），这里翻成 ``best_val``
    —— 翻译只在这一处发生，别处一律看不到 ``score``。
    """
    info = {
        "reason": rep.get("reason", "PVS搜索"),
        "depth": int(rep.get("depth", 0)),
        "actual_depth": int(rep.get("actual_depth", 0)),
        "best_val": int(rep.get("score", 0)),
        "time_ms": float(rep.get("time_ms", 0.0)),
        "nodes": int(rep.get("nodes", 0)),
        "nps": int(rep.get("nps", 0)),
        "tt_hit_rate": float(rep.get("tt_hit_rate", 0.0)),
        "qnode_ratio": float(rep.get("qnode_ratio", 0.0)),
        "score_type": rep.get("score_type", "static"),
    }
    # ``vcf_state`` 的非激活态在协议里是真正的 ``null``。缺字段与"没开 VCF"
    # 必须区分开：0 是 VCF_NO_WIN，一个**真实的结论**。
    state = rep.get("vcf_state")
    if state is not None:
        info["vcf_state"] = int(state)
        info["vcf_dist"] = int(rep.get("vcf_dist", 0))
        info["vcf_nodes"] = int(rep.get("vcf_nodes", 0))
    return info


# ---------------------------------------------------------------------------
# 6. 玩家抽象
# ---------------------------------------------------------------------------


_BAN_MODULE = None


def _local_engine(variant: str = "free"):
    """取该变体的本地 Python 引擎模块。

    ``free`` 就是模块顶部导入的 ``engine_local``；``ban`` 是 ``engine_ban``，
    **延迟导入**。延迟不是为了省几毫秒的解释器工作，而是为了把那 115ms 的
    冷启动（导入期建线表）留给真的要用禁手的人 —— 一局无禁手棋没有任何理由
    为一份它不用的引擎付启动成本，而 ``main.py`` 的启动路径就调本模块。
    """
    global _BAN_MODULE
    if config.variant_of(variant) == "free":
        return _local
    if _BAN_MODULE is None:
        import engine_ban as mod
        _BAN_MODULE = mod
    return _BAN_MODULE


def _board_size(board) -> int:
    """从棋盘对象本身取尺寸。ndarray 看 ``shape[0]``，list 看 ``len``。"""
    shape = getattr(board, "shape", None)
    if shape is not None and len(shape) >= 2:
        return int(shape[0])
    return len(board)


def _local_for(board, variant: str = "free"):
    """取该变体的本地引擎，并把它切到**这张盘**的尺寸。

    ``configure_size`` 在尺寸没变时立即返回，所以每次调用都调一遍是安全的；
    它只在两局之间真正重建表（见 ``engine_local.configure_size``）。
    """
    mod = _local_engine(variant)
    mod.configure_size(_board_size(board))
    return mod


def static_eval(board, player, variant: str = "free"):
    """按**这张盘自己的尺寸**算静态估值。

    ``engine_local.evaluate`` 读的是模块级表（线、Zobrist、邻接），那些表由
    ``configure_size`` 重建。直接 ``from engine_local import evaluate`` 再调用，
    表可能还停在上一个尺寸上 —— 小盘评估会按 19×19 的线去算，分数**不会报错**，
    只是错的。所以凡是从棋盘形状推尺寸的调用点一律走这里，不要自己 import
    ``evaluate``。
    """
    mod = _local_for(board, variant)
    return mod.evaluate(mod.Board.from_array(board), player)


def candidates_for(board, variant: str = "free"):
    """该局面下的候选点索引（与搜索同源，按当前尺寸的表算）。"""
    mod = _local_for(board, variant)
    return mod.Board.from_array(board).candidates()


class LocalAIPlayer:
    """本地 Python 引擎。**永远是可用答案**，也是降级的目标。"""

    name = "local"

    def __init__(self, variant: str = "free") -> None:
        self._variant = config.variant_of(variant)

    def ai_move(self, board, me, level, cancel=None):
        # ``use_book`` 跟着变体走：禁手引擎里开局库整体是关的
        # （``engine_ban.USE_OPENING_BOOK``，那张表是在无禁手规则下生成的，
        # 它的合法性没有被验证过）。传 False 之后那一手的 ``reason`` 从
        # 「开局库」变成「开局规则」—— 面板上不能让一次没发生的查表冒充成
        # 发生过的。
        mod = _local_for(board, self._variant)
        return mod.ai_move(
            board, me, level, cancel=cancel, use_book=(self._variant == "free"))


class RemoteAIPlayer:
    """C++ 服务端。**任何失败都抛 ``_RemoteError``，由 ``ai_move`` 翻译成降级。**

    它自己不做降级 —— 于是"什么时候用本地"这条规则只在一个地方定义。
    """

    name = "cpp"

    def __init__(self, client: _ServerClient) -> None:
        self._client = client
        self._variant = client.variant

    def ai_move(self, board, me, level, cancel=None):
        cfg = _cfg_with_book(_cfg_for(level), level, self._variant)
        idx, info = self._client.compute(board, me, cfg, cancel)
        # 尺寸从盘面取 —— 棋盘形状是唯一真源，假客户端（测试里顶替 socket 的
        # 那个）不必为了这个属性多长一根轴。
        n = int(board.shape[0])
        if idx < 0:
            # 服务端返回了"没有合法着法"。本地引擎在同样情形下会退到
            # ``bd.candidates()[0]``，这里也照做 —— 让调用方永远拿到一个
            # 走法，而不是一个需要它自己判断的 -1。
            local = _local_for(board, self._variant)
            fallback = local.Board.from_array(board).candidates()[0]
            return (fallback // n, fallback % n, info)
        return (idx // n, idx % n, info)


_LOCAL_PLAYER = LocalAIPlayer()
_LOCAL_PLAYER_BAN = LocalAIPlayer("ban")

#: 19×19 的两条连接保持模块级句柄 —— 旧测试用 monkeypatch 直接换掉它们
#: （``tests/test_remote_client.py`` / ``test_custom_difficulty.py``），
#: ``_client()`` 对 19 必须返回这两个对象，而不是缓存里的副本。
_CLIENT = _ServerClient("free", 19)
_CLIENT_BAN = _ServerClient("ban", 19)
_REMOTE_PLAYER = RemoteAIPlayer(_CLIENT)
_REMOTE_PLAYER_BAN = RemoteAIPlayer(_CLIENT_BAN)

atexit.register(_CLIENT.shutdown)
atexit.register(_CLIENT_BAN.shutdown)

#: 非 19 的连接按 ``(variant, size)`` 缓存。**同一变体只保留一个尺寸的进程**
#: —— 每份服务端常驻 48 MiB 置换表，四个尺寸同时开着就是四倍。
_CLIENTS = {}
_CLIENT_LOCK = threading.Lock()


def _client(variant: str = "free", size: int = 19) -> _ServerClient:
    """该 ``(变体, 尺寸)`` 的连接。**变体名不合法就抛**（``config.variant_of``），
    不静默取默认的那一个 —— 一个拼错的变体名接到无禁手引擎上，症状是
    "禁手开关没生效"，而那一头隔着整个搜索。尺寸同理（``config.board_size_of``）。

    19 返回模块级 ``_CLIENT`` / ``_CLIENT_BAN``（测试的 monkeypatch 缝）。
    其它尺寸按需创建，并把**同变体其它尺寸**的连接收掉：一局棋同一时刻只有
    一个尺寸，留着上一个尺寸的服务端只占内存。
    """
    variant = config.variant_of(variant)
    size = config.board_size_of(size)
    _LAST_SIZE[variant] = size
    if size == 19:
        return _CLIENT_BAN if variant == "ban" else _CLIENT
    key = (variant, size)
    cl = _CLIENTS.get(key)
    if cl is not None:
        return cl
    with _CLIENT_LOCK:
        cl = _CLIENTS.get(key)
        if cl is not None:
            return cl
        for k, old in list(_CLIENTS.items()):
            if k[0] == variant and k != key:
                old.shutdown()
                del _CLIENTS[k]
        # 19 的进程也收掉（对象保留，下次用 19 会惰性重连）。
        if variant == "ban":
            _CLIENT_BAN.shutdown()
        else:
            _CLIENT.shutdown()
        cl = _ServerClient(variant, size)
        _CLIENTS[key] = cl
        atexit.register(cl.shutdown)
        return cl


def _remote_player(variant: str = "free", size: int = 19) -> "RemoteAIPlayer":
    """取该 ``(变体, 尺寸)`` 的远程玩家。

    19 返回模块级 ``_REMOTE_PLAYER`` / ``_REMOTE_PLAYER_BAN`` —— 旧测试用
    monkeypatch 换掉它们的 client，这条缝必须保留。其它尺寸现建（对象很轻，
    重的是它持有的连接，而连接由 ``_client`` 缓存）。
    """
    variant = config.variant_of(variant)
    size = config.board_size_of(size)
    if size == 19:
        return _REMOTE_PLAYER_BAN if variant == "ban" else _REMOTE_PLAYER
    return RemoteAIPlayer(_client(variant, size))


# ---------------------------------------------------------------------------
# 7. 搜索入口
# ---------------------------------------------------------------------------


def _has_stones(board) -> bool:
    """盘上是否已有棋子。用于把空盘路由给本地开局库。"""
    any_ = getattr(board, "any", None)
    if any_ is not None:
        return bool(any_())
    return any(v for row in board for v in row)


def ai_move(board, ai_player, depth, cancel=None, *, variant="free"):
    """搜索一步。

    签名与重构前**逐字相同**（``cancel`` 是第 4 个位置参数，非 keyword-only），
    返回 ``(r, c, info)``。``depth`` 的语义是**难度档位 1..5**，不是搜索深度。
    ``variant`` 选规则：``"free"`` 无禁手 / ``"ban"`` 禁手（跑 RIF 三三、四四、
    长连禁手，只有黑方受禁）。它是 keyword-only 的**新增**参数，位置参数一个
    没动 —— 所有既有调用方（``main.py``、``tools/``、测试）不受影响。

    路由规则只有两条：

    1. **空盘与开局库命中走本地。** 开局是唯一必须零延迟的一手（用户点
       "开始"之后立刻要看到落子），一次网络往返换不来任何东西；而且
       ``reason='开局库'`` 只有本地能产出，挪到服务端会让日志里出现一个
       服务端没有的理由。禁手变体下第二条闸门直接不成立（那张表是**无禁手**
       规则下生成的，见 ``engine_ban.USE_OPENING_BOOK``）。
    2. **其余走远程，失败即降级。** 降级是**静默**的：不弹窗、不抛异常，
       只在 stderr 留一行原因，面板上那一行改成「Python (本地)」。

    **开局库的闸门必须是"查表命中"，不能是"盘上子少"。** 写成
    ``stone_count <= BOOK_STONES`` 就把 `opening_move` 里那条"紧贴对手第一子、
    偏移按固定顺序取第一个空点"的规则一并激活了 —— 那条规则只管一种局面、
    从不搜索，于是对手第一手下在非标准位置（比如角上）时，白方会从一个固定
    偏移里挑一手，而不是搜索。那是**降智**，而且旧版 `_OPENING_BOOK` 正因为
    键格式不匹配从未走到过那里，所以它今天不是现有行为。

    **禁手变体不是另一条代码路径，而是同一条路径换了一套引擎。** 两种变体都
    走"空盘本地 → 开局库本地 → 远程 → 降级本地"这四段，差别全在
    ``_local_engine`` / ``_client`` 取到的那一对实现上。
    """
    size = _board_size(board)
    eng = _local_for(board, variant)
    if not _has_stones(board):
        # 面板上记「开局库」（禁手变体下这一格显示的是「开局规则」），**不记
        # "Python (本地)"**：查表不是降级，标成 Python 会让面板在整局第一步就
        # 报出一个假警。它也不走 C++ —— 开局是唯一必须零延迟的一手，一次网络
        # 往返换不来任何东西。
        _note("book", variant=variant)
        return eng.ai_move(board, ai_player, depth, cancel=cancel,
                           use_book=(variant == "free"))
    if variant == "free" and _local.book_lookup(board, ai_player) is not None:
        # 同上：查表不是降级，也不是 C++，报「开局库」。
        _note("book", variant=variant)
        return eng.ai_move(board, ai_player, depth, cancel=cancel)

    try:
        out = _remote_player(variant, size).ai_move(
            board, ai_player, depth, cancel)
    except Exception as exc:
        # 兜住所有 Exception：这一层是纯粹的性能优化，没有资格让一局棋中断。
        # BaseException（KeyboardInterrupt / SystemExit）不在此列，照常穿透。
        _note("local", exc, variant=variant)
        return eng.ai_move(board, ai_player, depth, cancel=cancel,
                           use_book=(variant == "free"))
    _note("cpp", variant=variant)
    return out


_analyze_warned = False


def analyze(board, me, level, cancel=None, cfg=None, variant="free"):
    """逐候选分析一个局面（战后复盘用）。返回 ``(best_idx, best_val, cands, info)``。

    ``cands`` 是 ``[(idx, val), ...]``，``best_idx`` 是引擎在本局面会走的着法
    （线性格索引）。空盘返回 ``(-1, 0, [], {})`` —— 没有候选就无所谓最优。

    **不走开局库、不走空盘快捷路。** 复盘要的是"这一手在这个局面里值多少分"，
    而开局库只给得出一个着法与它的分值，给不出一张可比对的表；拿库里那句结论
    去和搜索表混在一起，"最优点"的来源就不可解释了。

    **降级到本地时不动面板上的引擎指示器。** `ai_move` 的降级走 `_note("local")`
    把面板那一行改成「Python (本地)」，那是**对局中**的实时状态；复盘发生在对局
    **结束之后**，那时把面板改掉是在报告一件已经过去的事。所以这条路只往 stderr
    打一行限流警告（限流标记与 `ai_move` 的分开，互不顶掉），`_note` 一次都不调。

    ``cfg`` 可以**显式传一份配置**覆写按 ``level`` 查出来的那份。自定义局靠它把
    "开局那一刻快照的参数"交给复盘 —— 否则用户打完棋之后再打开自定义弹窗改几个
    数字，这一局的复盘结果就跟着变了。默认 ``None`` 时仍走 ``_cfg_for(level)``，
    所以所有预设档的行为一个字都没变。

    ``variant`` 选规则，与 ``ai_move`` 同一个含义。**复盘必须用本局那一套规则**：
    禁手局里黑方的一手值多少分，只有按禁手规则算出来的那个数才有意义 —— 用无禁手
    的刻度去评一盘禁手棋，被禁的着法会被算成好棋。
    """
    global _analyze_warned
    if not _has_stones(board):
        return -1, 0, [], {}
    if cfg is None:
        cfg = _cfg_for(level)
    cfg = _cfg_with_book(cfg, level, variant)
    try:
        idx, info, cands = _client(
            variant, _board_size(board)).analyze(board, me, cfg, cancel)
    except Exception as exc:
        # 与 `ai_move` 同一条兜底哲学：这一层是性能优化，没有资格让复盘中断。
        # BaseException 照常穿透。
        if not _analyze_warned:
            _analyze_warned = True
            print(f"[复盘] 降级到本地 Python 引擎：{type(exc).__name__}: {exc}",
                  file=sys.stderr)
        local = _local_for(board, variant)
        # **`time_limit` 钳到本地引擎自己的最高档。** 本地 Python 引擎只有三档，
        # 顶格 15 秒（`engine_local.DIFFICULTY`），而这里的 `cfg` 可能是
        # 「Gomocup」那一份（300 秒）—— 原样转发会让"没有 C++ 引擎的机器上复盘
        # 一局长考棋"变成每手 255 秒的纯 Python 搜索，一局几十手就是几小时。
        #
        # 上限取**本地引擎自己认定的最高档**，不是随便一个数：那是本项目对
        # "这个引擎再多给时间能不能变强"给出的实测答案（见 `engine_local` 那条
        # 饱和注释）。超过它的部分只买墙钟，不买棋力。
        #
        # 副作用要说清：自定义档的滑杆到 60 秒，回退机上的复盘也会被压到 15 秒。
        # 1–3 档的 `time` 本来就在上限之下，`min` 对它们恒等，行为一个字没变。
        limit = min(float(cfg["time"]), _local_max_time(local))
        return local.analyze(board, me, level, cancel=cancel, time_limit=limit)
    if not cands:
        # 与 `engine_local.analyze` 同一条归一：没有可比的最优解（空盘 /
        # 满盘 / 一轮都没跑完）。判据是"表空"而不是"idx < 0" —— 空盘时
        # `_search` 会退回天元当返回值，只看 idx 会把一手无根据的棋报成最优解。
        return -1, 0, [], info
    return idx, int(info.get("best_val", 0)), cands, info


def new_game():
    """清空跨局面的持久状态。

    **本地与远程都要清，但只有本地能立刻清。** 本地引擎的置换表活在模块级
    ``_ENGINE`` 里，同步调用即完成；服务端的置换表同样跨请求保留（这是迭代
    加深收益的来源，跨**局**保留则是缺陷，见 ``search.h`` 的 ``reset``）。

    这里**只打一个标记**、不发网络请求，理由是 ``main.py:911`` 在 UI 主线程上
    调用它 —— 那是启动路径的一部分（``main.py:126`` 记了启动成本），一次连接
    超时就是一次肉眼可见的界面卡顿。真正的 ``reset`` 由下一次 ``ai_move`` 在
    子线程里补发，服务端按 FIFO 处理，语义与"先 reset 再 compute"完全一致。

    **两个变体都清。** 只清这一局用的那一个，上一局留下的跨局面状态就会在下次
    切到另一套规则时接着生效。
    """
    _local.new_game()
    if _BAN_MODULE is not None:
        # 没导入过就说明从没开过禁手局，那个模块里也就没有任何状态要清 ——
        # 而 import 它是 115ms 冷启动，走的是 UI 主线程的启动路径。
        _BAN_MODULE.new_game()
    # 所有尺寸、两个变体的连接都打上 reset 标记：下一局可能换尺寸，旧尺寸的
    # 置换表同样不能带过去。同一对象只标记一次（19 的两个句柄也在 _CLIENTS 外）。
    seen = set()
    for cl in list(_CLIENTS.values()) + [_CLIENT, _CLIENT_BAN]:
        if id(cl) in seen:
            continue
        seen.add(id(cl))
        cl.mark_reset_needed()
