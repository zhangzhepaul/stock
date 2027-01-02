# -*- coding: utf-8 -*-
"""双结合实盘版（底稿：双思路融合 user_strategy_v2）

实盘（is_trade() 为真）走：
  · 当日行情只认 get_snapshot，不用历史 K 线补快照；指数也不退回分钟/日线，也不拿沪深300/深证综指代替
  · 买入和观察都核验 L2 / 逐笔；主力净流入、净额比上穿按原条件。L2 缺失时不改走快照金额
  · 加速买指数门打开：上证、深证都须站上含当日 MA5，且相对昨收涨不少于 1%
  · TRADE_ENABLE=True 时向券商真实下单；持仓台账、观察状态和当日卖出/早判/订单计数跨日、重启后读回

观察从买入当天开始，不只在卖出后才开始：
  · 策略买入或手工买入纳入台账时，立刻开持仓观察会话
  · 持仓期间每个 15 分钟窗口打印板块窗、观察持仓和跟踪会话
  · 清仓且台账移除后，同一套会话转入卖出后 3 个交易日接回观察
  · 观察成立默认只记日志，不自动下接回单（REBUY_OBS_AUTO_ORDER=False）

回测回退仍留在同一文件，仅当 is_trade() 为假时启用：
快照缺失时用 get_history 补当日 OHLC；无 L2 时买入门槛放行。
回测启动会丢掉研究目录里上一轮的持仓台账、a_pass 历史、观察状态和当日盘中状态。
实盘仍读回这些文件。

用法：Ptrade 分钟频率，上传 board_map.json / daily_params.json。
"""

_DOC_ORIG_V2 = """双思路融合版（A 为主 + B 市场气氛加速确认）

骨架来自 A：大阳硬门槛速判 / ETF·打股 / 卖出栈 / L2 / 台账。
融合要点：
  · 每 5 分钟先评估市场级 B_pass（B 不必与 A 同板块）并做加速买选股，再评估 14:00 常规买用的旧速判（brief_judge / eval_a_executable）。旧速判只给 14:00 常规买缓存和记录，不是加速买 A
  · 加速买须 A 和 B 都通过：加速买A = pick_accel_buy_target 选出股票或 ETF；选不出则加速买A不通过、本档不买。B 仍要含当前的 4 档中 ≥3 且当前 B 过（_b_window_ok）
    加速买不受深证跌势B / ETF弱阳 / 过热A 改打股限制：硬门槛、规则C、大涨池通过后优先买股票，没有合格股再买对应ETF。因此旧速判因「改打股但没有合格股票」判不开时，加速买仍可退回买 ETF
    加速买另加指数门：上证、深证都须现价严格高于含当日的 MA5，且相对昨收上涨不少于 1%；缺行情/昨收/收盘不足4根，或收盘序列未停在上一交易日/含今日/涨幅昨收与序列末日对不上，则本档不开
    禁加速、已有持仓、当日已买仍拦截加速买
  · 常规买：BUY_TIME（默认 14:00）纯 A 速判（brief_judge / eval_a_executable 缓存）；与加速买防双开。14:00 常规买仍走原打股规则，不套加速买指数门，也不用加速买选股
  · 14:00 早判未过闸：14:00 起的常规买和加速买都只记录、不开仓；早判出错则直接按各自规则
  · 交易日 T-1/T-2 曾真正买入成交 A，且该买入日上证、深证收盘都是阳线，
    并且上影÷实体都 <0.55 → 才禁加速买
    （仅出现可买信号、没有登记买入，不算；收阴或上影过长则不禁加速）
  · 上述回看默认不禁常规买
  · 14:45 只做尾盘卖出与落盘；14:50 确认清仓后结构接回卖出量 1/2
  · 实盘卖单挂出过久会追价重挂；14:46–14:56 继续跟进尾盘卖单
  · 接回用买入日 D 历史 O/C 实体中位 + 14:50 现价；打股接回 exit_date=D+2
  · 可买：板块 ETF + 上证(600/601/603/605)/深证(000/001/002/003)/创业板(300/301)；禁 688/北交所

当前下单开关：TRADE_ENABLE=True，实盘向券商真实下单。
若改回 False，则只跑信号、台账和日志，不向券商下单。
"""  # noqa: E501 — _DOC_ORIG_V2 仅留档对照，不参与运行

import json
import math
import datetime

# 国金 Ptrade UAT / 回测沙箱会静态扫描并禁止 os 标准库（错误码3: os被禁止使用）。
# try/except 兜不住——扫描器在执行前就拦截。因此本文件完全不引入该标准库，
# 台账读写一律走下方纯内置降级（open 探测 / 直接覆盖写）。判定链不受影响。

# ═══════════════════════════════════════════════════════════════════════════
# 配置区：改这里就够了
# ═══════════════════════════════════════════════════════════════════════════

# ★ 实盘下单开关：True=向券商真实下单；False=只跑信号/台账/日志
TRADE_ENABLE = True
# 回测无 L2：买入路径（速判硬门槛 / 打股选股 / 加速 B 头名 fund）L2 门槛放行
BACKTEST_L2_BUY_PASS = True
# 接回观察四条全满足时只记日志，不自动接回下单
REBUY_OBS_AUTO_ORDER = False
OBS_BIG_ORDER_MIN = 200000.0   # 观察口径：单笔≥20万（与 L2_BIG 一致）
OBS_SLOT_MIN = 15              # 15 分钟窗口
OBS_POST_SELL_DAYS = 3         # 卖出后再观察 N 个交易日
OBS_LIANBAN_LOOKBACK = 12      # 连板高度回溯日线根数
OBS_RECOVER_BUMP = 0.5         # 低点收回：现价涨幅须比会话最低涨幅高出至少 0.5 个百分点
OBS_PULLBACK_DROP = 0.3        # 收回后再回落超过该幅度（百分点）视为回调窗
BACKTEST_L2_PASS_FUND = 0.01   # 放行时占位主力净额（亿元），仅过 fund>0 门槛

POSITION_PCT_ETF = 0.50     # 每次开仓：ETF 占总资产 50%
POSITION_PCT_STOCK = 0.50   # 每次开仓：打股占总资产 50%
MAX_ORDERS_PER_DAY = 8      # 单日下单次数上限，只拦截买入，卖出不受限
SELL_CHASE_MIN = 3          # 盘中卖单挂出 N 分钟未成交且现价低于挂单价 → 撤单重挂
SELL_CHASE_MAX = 3          # 每只每天最多追价次数
SELL_CANCEL_RETRY_MIN = 2   # 追价撤单 N 分钟后原单仍在 → 重新撤单
SELL_REJECT_MAX = 3         # 同一只股票当天卖单被拒 N 次后暂停盘中重试，14:45 再处理
EOD_FOLLOW_UNTIL = "14:56"  # 14:45 之后继续跟进卖单到这个时刻（14:57 起收盘集合竞价不能撤单）
EOD_CHASE_MIN = 2           # 尾盘卖单挂出 N 分钟未成交且现价低于挂单价 → 撤单重挂
EOD_RETRY_MAX = 3           # 尾盘每只最多重挂次数
ZERO_CONFIRM_TIMES = 3      # 连续 N 分钟读到券商持仓为 0 才删除台账
BUY_TIME = "14:00"          # 速判+开仓时点："14:00" 或 "14:45"；尾盘卖出与资金落盘固定 14:45
BUY_REQUIRE_EARLY_GATE = True   # True：14:00 早判未过闸时，14:00 起只记录速判结论、不开仓；False：不看早判
SIGNAL_WINDOW_MIN = 15      # 时点后多少分钟内允许下单（防止延迟补单）
BUY_BUFFER = 0.004          # 买入限价 = 现价 × (1+0.4%)，提高成交概率
STALE_DAYS = 7              # 参数包超过 N 天视为过期，拒绝下单
PARAM_FILE = "daily_params.json"          # 可选兜底（旧链路）
BOARD_MAP_FILE = "board_map.json"         # 静态成分表（主链路，偶尔更新）
FUND_YEST_FILE = "fund_ratio_yest.json"   # 策略尾盘自写：次日 amt_ratio_prev
POSITION_LEDGER_FILE = "position_ledger.json"   # 研究环境下的跨日持仓台账
OBS_STATE_FILE = "obs_state.json"              # 持仓观察 / 卖出后跟踪，重启读回
INTRADAY_STATE_FILE = "intraday_state.json"    # 当日卖出/早判/接回/订单计数，盘中重启读回
HIST_DAYS = 30                            # 自建均线/等权序列拉取天数
HIST_FQ = "pre"                           # 个股/ETF 日线前复权，避免除权除息扭曲均线
REBUILD_MAX_DROP = 0.05                   # 行情自建缺数据个股超过此比例 → 保留现有参数包
EXCLUDE_BJ = True                         # PTrade 取不到北交所日线：成分表中的北交所股票明确剔除
# 持仓台账必需字段（硬性要求 3）：重启读回时逐条补齐，缺一不可
LEDGER_FIELDS = ("code", "kind", "name", "etf", "open_date", "entry_px",
                 "buy_entries", "in_buy_signal", "exit_date")
A_PASS_DAY_FILE = "a_pass_day.json"       # 每日是否真正买入 A，供 T+1/T+2 禁买

# ── 融合开关（A 为主 + B 气氛加速）────────────────────────────────
ACCEL_BUY_ENABLE = True
ACCEL_LOOKBACK = 4
ACCEL_NEED = 3
ACCEL_REQUIRE_LAST = True
ACCEL_INDEX_PREV_TOL = 0.02     # 快照昨收与收盘序列末日允许的价格误差；对不上则本档指数门不通过
PRIOR_A_BLOCKS_ACCEL = True     # T-1/T-2 已买入A，且该日上证+深证收盘都阳、上影÷实体<0.55 → 禁加速买
PRIOR_A_BLOCKS_REGULAR = False  # T-1/T-2 已买入A → 是否禁常规买（默认不禁）
PRIOR_A_BLOCKS_ALL_BUYS = False # 旧名兼容：True 等价于加速+常规都禁
HALF_REBUY_ENABLE = True
HALF_REBUY_TIME = "14:50"
HALF_REBUY_REQUIRE_FLAT = True
HALF_REBUY_ONLY_NEXT_DAY = True
HALF_REBUY_MID_FROM_HISTORY = True
B_STRENGTH_PARTIAL_MIN = 2000
B_THEME_BUY_NORMAL_BREADTH = 0.65
B_LARGE_SECTOR_MIN_SIZE = 80
B_STRENGTH_LIMIT_UP_SCORE = 350
B_STRENGTH_RISE9_SCORE = 250
B_STRENGTH_RISE8_SCORE = 150
B_STRENGTH_RISE7_SCORE = 100
B_STRENGTH_RISE9_THRESHOLD = 0.09
B_STRENGTH_RISE8_THRESHOLD = 0.08
B_STRENGTH_RISE7_THRESHOLD = 0.07
B_L2_FLOW_CONFIRM_THRESHOLD = 2e7
B_BROAD_EXCLUDED = set(["保险", "银行", "煤炭"])
REBUY_REASON_ALLOW = (
    "打股次日", "冲高回落", "开仓次日冲高回落", "半仓后尾盘清", "回落",
)
REBUY_REASON_DENY = (
    "阴柱双杀", "硬止损", "极端清仓", "规则C", "+10%", "止盈", "进入买入条件",
)

# 卖出栈阈值
TAKE_PROFIT_PCT = 10.0           # ETF 浮盈止盈 %
ETF_NEXTDAY_PULLBACK_PCT = 2.0   # ETF 开仓次日：收盘相对最高价回落 ≥2%
STOCK_PULLBACK_PCT = 1.0         # 打股次日：自最高价回落 1% → 卖 50%
STOCK_PULLBACK_CLEAR_PCT = 2.0   # 打股次日：自最高价回落 2% → 清仓
STOCK_GAP_OPEN_PCT = 5.0         # 打股次日：开盘相对昨收高开 ≥5% → 启用宽回落
STOCK_GAP_PULLBACK_PCT = 3.0     # 高开时：自最高价回落 3% → 卖 50%
STOCK_GAP_PULLBACK_CLEAR_PCT = 4.0  # 高开时：自最高价回落 4% → 清仓（与半仓间距仍 1%）
STOCK_LIMITUP_DROP_PCT = 5.0     # 打股卖出日触及涨停：现价须比涨停价低 ≥5% 才允许卖
STOCK_HALF_SELL_FRAC = 0.50      # 回落达半仓线时卖出比例
EXIT_CONFIRM_BARS = 2            # 盘中卖出：同一条件连续 N 分钟成立才下单（滤毛刺）
STOCK_HALF_CONFIRM_BARS = EXIT_CONFIRM_BARS  # 旧名兼容
SELL_BUFFER = 0.004              # 卖出限价 = 触发价 ×(1−0.4%)，提高成交概率
PULLBACK_PCT = STOCK_PULLBACK_PCT   # 旧名兼容：历史脚本/用例继续可用
RE_ENTRY_TAG = "进入买入条件"      # ④ 卖出原因关键字；14:45 据此拦截同板块当日买回
YIN_SHAPES = ("小阴柱", "阴柱", "中阴柱", "大阴柱")
YANG_SHAPES = ("小阳柱", "阳柱", "中阳柱", "大阳柱")   # ④ 合格大阳（对齐 candle_shape.py）

# 门槛常量（与本地脚本逐条一致，勿随意改）
BOARD_RET_MIN = 2.0
BOARD_BODY_MIN = 2.0
UOB_MAX = 0.55
SCALE_RATIO_MIN = 0.40
EXT20_MAX = 10.0
MKT_WAIVE_OTHER_RET_MIN = 2.0
ABOVE_OPEN = 0.5
# 阴柱双杀的 ETF 跌幅门槛复用板跌幅门槛（任务书：勿另造阈值）
ETF_RET_MIN = BOARD_RET_MIN
# 早判「昨指数大阳」口径（对齐 _intraday_early_yang.py::is_idx_big / build_context）
YANG_RET_MIN = 1.0
YANG_BODY_MIN = 1.5

GATE_CFG = {
    "10:30": {"bounce": 1.0},
    "11:30": {"bounce": 1.2},
    "14:00": {"bounce": 1.2},
}

# L2 主力资金（对齐日记 / tushare moneyflow：大单+特大单）
# 单笔成交额 ≥ L2_BIG 计入主力；方向用逐笔 business_direction（PTrade：1=买 0=卖）
L2_BIG = 200000.0          # 元；≥20万 = 大单（含特大）
L2_PAGE = 200               # get_individual_transaction 单页上限
L2_MAX_PAGES = 2000         # 单票单次最多续拉页数（约 40 万笔）；盘中增量累计，通常远低于此
L2_RETRIES = 2              # 单页取数失败后的重试次数
L2_PREFETCH_SEC = 15        # handle_data 每分钟最多花多少秒预拉逐笔
L2_TASK_SEC = 120           # 普通 5 分钟档最多花多少秒拉逐笔；超时的股票本时点记为不可用
L2_BUY_TASK_SEC = 240       # 常规买时点最多花多少秒拉逐笔，须在下一档之前结束
FUND_YEST_DEADLINE = "14:49:30"   # 尾盘落盘最晚拉到此刻，未拉完的先不写，免得拖住 14:50 接回
L2_SECTOR_MAX_MISS = 0.20   # 板块内取数失败的成分股不超过此比例时，用其余成分股合计
L2_SAVE_FALLBACK_FROM = "14:30"  # 尾盘没拉完的股票，预拉数据更新到此时刻之后就用它落盘
L2_PROBE_CODE = "600519.SS"
# 先试 2 再试 1；增量累计要求位置 0 为当日最早一笔，运行时按成交编号确认方向
L2_SEARCH_DIRECTIONS = (2, 1)
# 离线自测兜底：无 L2 API 时可用快照金额字段（total_buy_amt 等）；实盘有 L2 时绝不走内外盘量
FUND_BUY_AMT_FIELDS = ("total_buy_amt", "buy_amt", "buy_amount", "active_buy_amount")
FUND_SELL_AMT_FIELDS = ("total_sell_amt", "sell_amt", "sell_amount", "active_sell_amount")

STATE = {"fund_src": None, "snap_logged": False,
         "fund_mode": "pending",  # l2 | pending | none
         # l2=已确认；pending=API 在但暂无逐笔（开盘前常见）→ 盘中重探；
         # none=无 API（l2_api_missing）→ 仅离线自测可走快照金额兜底
         "l2_api_missing": False,
         "l2_fields": {},        # 逐笔字段名映射
         "l2_cache": {},         # "YYYYMMDD|code" → fund dict / None
         "l2_acc": {},           # code → 当日逐笔增量累计状态
         "l2_dir": None,         # 当日确认的 (search_direction, 是否从早到晚)
         "positions": {},        # 跨日持仓台账 {code: {...}}；见「卖出栈」区
         "exit_signaled": {},    # 当日已报过的卖出信号，避免 TRADE_ENABLE=False 刷屏
         "no_rebuy": {},         # "YYYYMMDD|板块名"：当日因④卖出，14:45 不买回
         "ledger_warned": False,
         "board_map": None,           # 启动缓存；盘中行情自建用
         "need_market_rebuild": False,  # True：等盘中 get_history 可用后再合成
         "hist_blocked": False,       # initialize 阶段禁 get_history
         "hist_block_logged": False,
         "watch_hm": None,
         "a_pass_slots": [],
         "b_pass_slots": [],
         "a_pass_day": False,
         "buy_blocked": False,
         "buy_blocked_reason": "",
         "accel_blocked": False,
         "accel_blocked_reason": "",
         "day_bought": False,
         "bought_today": False,   # 当天是否新开过仓；隔夜持仓卖掉后不再挡住当日新开
         "sold_qty_today": {},
         "sold_reason_today": {},
         "rebuy_meta": {},
         "half_rebuy_done": False,
         "b_pass_cache": {},
         "a_exec_cache": {},
         "obs_holdings": {},       # code → {sector, buy_date, max_h, second_h, height_tag}
         "obs_saved_refs": {},     # 清仓后保留的买入日梯队，供接回后恢复
         "obs_sessions": [],       # 买入起跟踪；清仓后转入卖出后接回观察
         "obs_last_slot": None,
         "obs_win_prev": {},       # 逐窗日志用的上一窗板块/会话快照，只给打印，不参与判定
         "obs_height_close_done": None,  # YYYYMMDD 买入日收盘梯队是否已记
         "early_gate": None,       # (YYYYMMDD, 是否过闸)；盘中重启读回
         }


# ═══════════════════════════════════════════════════════════════════════════
# 基础工具
# ═══════════════════════════════════════════════════════════════════════════

def fnum(x, d=0.0):
    try:
        return float(x)
    except Exception:
        return d


def num(*vals):
    """返回第一个非空且非 nan 的数值。"""
    for v in vals:
        if v is None:
            continue
        try:
            f = float(v)
        except Exception:
            continue
        if f == f:          # 排除 nan
            return f
    return None


def norm_code(code):
    """统一代码后缀：PTrade 返回的持仓/委托代码常为 .XSHG/.XSHE，策略内部用 .SS/.SZ。"""
    if not code:
        return code
    s = str(code).strip()
    if "." not in s:
        return s
    bare, sfx = s.split(".", 1)
    sfx = sfx.upper()
    sfx = {"XSHG": "SS", "SH": "SS", "XSHE": "SZ"}.get(sfx, sfx)
    return bare + "." + sfx


def pick(d, names):
    if not isinstance(d, dict):
        return None
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return None


# 北交所代码段（与 gen_daily_params.py::BJ_PREFIX、网站 sync_board_config.py::pfx 一致）
BJ_PREFIX = ("920", "43", "83", "87", "88")


def is_bj_code(code):
    raw = str(code or "").upper()
    return raw.endswith(".BJ") or raw.split(".")[0].startswith(BJ_PREFIX)


def limit_up_pct(code, name=""):
    """涨停幅度（%）：ST 5 / 主板 10 / 创科 20 / 北交 30。

    与 _brief_history.py::limit_up_pct、_pick_stock_1445.py::limit_up_pct 一致；
    北交判定补齐 920 新代码段，并对后缀已是 .BJ 的代码兜底（30%）。
    """
    nm = (name or "").upper()
    raw = str(code)
    bare = (raw.replace(".SS", "").replace(".SH", "")
            .replace(".SZ", "").replace(".BJ", ""))[-6:]
    if raw.upper().endswith(".BJ"):
        return 30.0
    # 创业板/科创板及科创板 ETF（588/589）为 20%，这些板块的 ST 同样是 20%
    if bare.startswith(("300", "301", "302", "688", "689", "588", "589")):
        return 20.0
    if bare.startswith(BJ_PREFIX) or (bare.startswith(("8", "4")) and len(bare) == 6):
        return 30.0
    if "ST" in nm:
        return 5.0
    return 10.0


def is_limit_up(prev_close, close, high, code, name="", up_px=None):
    """是否涨停（买不进）。优先用快照涨停价 up_px；缺失时按 昨收×(1+涨停幅)。
    两者都留 0.2% 容差，与本地真源一致。

    high 只为与真源保持同一函数签名；真源判的是收盘价，不按最高价，
    以免偏离收盘回算口径（盘中触板后回落不会被误剔除）。
    """
    if not prev_close or close is None:
        return False
    up = fnum(up_px)
    if up > prev_close and up < prev_close * 2:
        return bool(close >= up * 0.998)
    thr = prev_close * (1 + limit_up_pct(code, name) / 100.0) * 0.998
    return bool(close >= thr)


def is_idx_big(ret, body_pct, yang, uob):
    """早判「昨日指数大阳」，与 _intraday_early_yang.py::is_idx_big 完全一致。"""
    if not yang or uob >= UOB_MAX:
        return False
    return ret >= YANG_RET_MIN or abs(body_pct) >= YANG_BODY_MIN


def _idx_feat(cur, prev):
    """两根 [date,o,h,l,c] → is_idx_big 所需特征，等价 build_context::feat_at。"""
    o, h, c = fnum(cur[1]), fnum(cur[2]), fnum(cur[4])
    pc = fnum(prev[4])
    if pc <= 0 or c <= 0:
        return None
    ret = (c / pc - 1) * 100
    bd = abs(c - o)
    upper = h - max(o, c)
    return {"ret": ret, "body_pct": bd / pc * 100, "yang": c > o,
            "uob": (upper / bd) if bd > 1e-12 else 0.0}


def idx_big_days(v, last_d, n=6):
    """返回 {yday_big, recent_big, yday_ret, src}：

    yday_big   = 参数包数据截止日（=昨收）那根指数K线是否构成大阳
    recent_big = 近 n 日是否出现过指数大阳（W 预警用）
    优先用参数包 bars 的真实 OHLC；bars 缺 last_d 时退化用 pcts（末位即截止日涨幅），
    避免拿更早一根冒充「昨日」。上证 + 深证分别调用。
    """
    last8 = str(last_d or "").replace("-", "")
    bars = [b for b in (v.get("bars") or [])
            if str(b[0]).replace("-", "") <= last8]
    aligned = bool(bars) and str(bars[-1][0]).replace("-", "") == last8
    feats, src = [], "ohlc"
    if aligned:
        for k in range(max(1, len(bars) - n), len(bars)):
            f = _idx_feat(bars[k], bars[k - 1])
            if f:
                feats.append(f)
    if not feats:
        # 退化路径：只有收盘涨跌幅，形态项（阳线 / 上影 / 实体）无法还原，
        # 以涨幅近似，至少保证「上证+深证都看 + 涨幅≥1%」不丢。
        pcts = [fnum(x) for x in (v.get("pcts") or [])][-n:]
        feats = [{"ret": r, "body_pct": abs(r), "yang": r > 0, "uob": 0.0}
                 for r in pcts]
        src = "pcts"
    bigs = [is_idx_big(f["ret"], f["body_pct"], f["yang"], f["uob"]) for f in feats]
    return {"yday_big": bool(bigs and bigs[-1]),
            "recent_big": any(bigs[-5:]),
            "yday_ret": feats[-1]["ret"] if feats else None,
            "src": src}


def _fmt_day(d):
    """任意日期对象/字符串 → YYYYMMDD；失败返回 ''。"""
    if d is None:
        return ""
    if hasattr(d, "strftime"):
        try:
            return d.strftime("%Y%m%d")
        except Exception:
            pass
    s = str(d).replace("-", "").replace("/", "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return s[:8]
    return ""


def _engine_is_backtest():
    """能判断时：True=回测，False=实盘/模拟盘。判断不了返回 None。"""
    try:
        return not bool(is_trade())
    except Exception:
        return None


def _is_live():
    """实盘/模拟盘：is_trade() 为真。判断失败不当成实盘。"""
    try:
        return bool(is_trade())
    except Exception:
        return False


def _buy_path_l2_relax():
    """回测无 L2 时，买入路径放行逐笔/主力门槛。"""
    if not BACKTEST_L2_BUY_PASS:
        return False
    if _engine_is_backtest() is not True:
        return False
    if STATE.get("l2_api_missing"):
        return True
    fm = STATE.get("fund_mode")
    return fm in (None, "pending", "none")


def _obs_l2_relax():
    """接回观察里依赖 L2 的子条件：回测无 L2 时按通过。"""
    return _buy_path_l2_relax()


def _log_backtest_l2_pass(label):
    """回测缺 L2 时静默放行。启动/当日说明由 _mark_backtest_l2_unavailable 打一次。"""
    return


def sector_fund_buy(sec, snaps, params):
    """买入判定用板块 fund；回测无 L2 时放行。"""
    fund, src = sector_fund(sec, snaps, params)
    if fund is None and _buy_path_l2_relax():
        _log_backtest_l2_pass("板块%s主力净额" % (sec.get("name") or "?"))
        return BACKTEST_L2_PASS_FUND, "backtest_pass"
    return fund, src


def _sync_sim_day(context=None):
    """把引擎当前交易日写入 STATE['sim_day']，供 today_str / _once / 跨日滚动。

    回测里 datetime.now() 是真实日历，必须用 context.current_dt，否则次日起
    「今日该时点已执行过」会全天误跳。
    实盘 initialize 偶发给出过期 current_dt（例如周一早上仍停在上周），
    若引擎日落后于交易日/本机日，改用较新的交易日，避免昨净额比被当成未来文件拒收。
    """
    dt = getattr(context, "current_dt", None) if context is not None else None
    if dt is None:
        try:
            dt = get_trading_day(0)
        except Exception:
            dt = None
    engine = _fmt_day(dt)
    trading = ""
    try:
        trading = _fmt_day(get_trading_day(0))
    except Exception:
        trading = ""
    wall = datetime.datetime.now().strftime("%Y%m%d")
    chosen = engine or trading or wall
    backtest = _engine_is_backtest()
    if backtest is not True and engine:
        cand = trading if trading and trading <= wall else ""
        try:
            wall_wd = datetime.datetime.strptime(wall, "%Y%m%d").weekday() < 5
        except Exception:
            wall_wd = False
        # 交易日接口也落后时，实盘工作日改用本机日
        if backtest is False and wall_wd and (not cand or cand < wall):
            cand = wall
        gap = 999
        try:
            gap = (datetime.datetime.strptime(wall, "%Y%m%d")
                   - datetime.datetime.strptime(engine, "%Y%m%d")).days
        except Exception:
            gap = 999
        # 无法判断是否回测时，只纠正「落后几天」的实盘启动，避免把远期回测日改掉
        allow = (backtest is False) or (backtest is None and 0 < gap <= 10)
        if allow and cand and engine < cand:
            if STATE.get("_cal_fix_logged") != engine + ">" + cand:
                log.info("[日历] 引擎日 %s 落后，改用 %s" % (engine, cand))
                STATE["_cal_fix_logged"] = engine + ">" + cand
            chosen = cand
    if chosen:
        STATE["sim_day"] = chosen
    return STATE.get("sim_day") or ""


def idx_big_gap(indices, last_d, n=8):
    """昨日之前最近一次指数大阳距昨日几个交易日；窗口内没有返回 999。

    对齐 _intraday_early_yang.py::build_context 的 gap。
    """
    last8 = str(last_d or "").replace("-", "")
    gap = 999
    for v in indices:
        bars = [b for b in (v.get("bars") or [])
                if str(b[0]).replace("-", "") <= last8]
        if bars and str(bars[-1][0]).replace("-", "") == last8:
            feats = [_idx_feat(bars[k], bars[k - 1])
                     for k in range(max(1, len(bars) - n), len(bars))]
        else:
            # 日线 OHLC 未对齐时与 idx_big_days 一样用收盘涨跌幅近似
            feats = [{"ret": r, "body_pct": abs(r), "yang": r > 0, "uob": 0.0}
                     for r in (fnum(x) for x in (v.get("pcts") or [])[-n:])]
        for back in range(1, len(feats)):
            f = feats[-1 - back]
            if f and is_idx_big(f["ret"], f["body_pct"], f["yang"], f["uob"]):
                gap = min(gap, back)
                break
    return gap


def today_str():
    """策略「今日」：优先回测/引擎日，其次 get_trading_day(0)，最后本机时钟。"""
    d = _fmt_day(STATE.get("sim_day"))
    if d:
        return d
    try:
        d = _fmt_day(get_trading_day(0))
        if d:
            return d
    except Exception:
        pass
    return datetime.datetime.now().strftime("%Y%m%d")


# ═══════════════════════════════════════════════════════════════════════════
# 参数包 / 成分表 / 行情自建
# ═══════════════════════════════════════════════════════════════════════════

def research_root():
    try:
        return get_research_path().rstrip("/") + "/"
    except Exception:
        return ""


def _read_json_at(path):
    try:
        f = open(path, "r")
        try:
            raw = f.read()
        finally:
            f.close()
        if not raw or not str(raw).strip():
            return None
        return json.loads(raw)
    except Exception:
        return None


def research_read_json(name):
    """读研究根或 upload_files/ 下的 JSON；找不到返回 None。"""
    root = research_root()
    if not root:
        return None
    for rel in (name, "upload_files/" + name):
        data = _read_json_at(root + rel)
        if data is None:
            continue
        if rel.startswith("upload_files/"):
            log.info("[启动] 读取 %s（upload_files/）" % name)
        return data
    return None


def research_write_json(name, data):
    """写研究根 JSON（禁 os 时直接覆盖写）。成功 True。"""
    root = research_root()
    if not root:
        return False
    path = root + name
    try:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        f = open(path, "w")
        try:
            f.write(payload)
        finally:
            f.close()
        return True
    except Exception as e:
        log.error("[落盘] 写 %s 失败：%s" % (name, e))
        return False


def drop_bj_from_params(p):
    """从参数包的板块成分和个股表里剔除北交所股票。"""
    if not EXCLUDE_BJ or not isinstance(p, dict):
        return p
    for sec in p.get("sectors") or []:
        if isinstance(sec.get("codes"), list):
            sec["codes"] = [c for c in sec["codes"] if not is_bj_code(c)]
    stocks = p.get("stocks")
    if isinstance(stocks, dict):
        for c in [c for c in stocks if is_bj_code(c)]:
            stocks.pop(c, None)
    return p


def load_params(quiet=False):
    """daily_params.json：研究根与 upload_files/ 都读，取数据截止日较新的一份。"""
    root = research_root()
    if not root:
        raise IOError(PARAM_FILE)
    best, best_key, best_rel = None, None, ""
    for rel in (PARAM_FILE, "upload_files/" + PARAM_FILE):
        data = _read_json_at(root + rel)
        if not isinstance(data, dict):
            continue
        key = (_fmt_day(data.get("last_data_date")), str(data.get("generated_at") or ""))
        if best is None or key > best_key:
            best, best_key, best_rel = data, key, rel
    if best is None:
        raise IOError(PARAM_FILE)
    if best_rel.startswith("upload_files/") and not quiet:
        log.info("[启动] 读取 %s（upload_files/）" % PARAM_FILE)
    return drop_bj_from_params(best)


def load_board_map():
    """board_map.json：两处都有且不同时，取与最新参数包成分更接近的一份。"""
    root = research_root()
    if not root:
        return None
    cands = []
    for rel in (BOARD_MAP_FILE, "upload_files/" + BOARD_MAP_FILE):
        data = _read_json_at(root + rel)
        if isinstance(data, dict) and data:
            cands.append((rel, data))
    if not cands:
        return None
    pick_i = 0
    if len(cands) == 2 and cands[0][1] != cands[1][1]:
        try:
            secs = load_params(quiet=True).get("sectors") or []
        except Exception:
            secs = []
        want = set((s.get("name"), c) for s in secs for c in (s.get("codes") or []))

        def diff(board):
            have = set((s.get("name"), m.get("code"))
                       for s in (board.get("sectors") or [])
                       for m in (s.get("members") or [])
                       if not (EXCLUDE_BJ and is_bj_code(m.get("code"))))
            return len(want ^ have)
        # 平局时用定时上传目录里的那份
        pick_i = 1 if diff(cands[1][1]) <= diff(cands[0][1]) else 0
    rel, data = cands[pick_i]
    if rel.startswith("upload_files/"):
        log.info("[启动] 读取 %s（upload_files/）" % BOARD_MAP_FILE)
    return data


def _trade_days_until_today(count):
    """以策略今日为终点的最近 count 个交易日（升序 YYYYMMDD）；取不到返回 []。

    显式传 end_date：实盘 initialize 阶段 get_trading_day 的基准日可能滞后。
    """
    today = today_str()
    end = "%s-%s-%s" % (today[:4], today[4:6], today[6:])
    try:
        raw = get_trade_days(end_date=end, count=count)
        days = sorted(set(x for x in (_fmt_day(v) for v in raw) if x and x <= today))
    except Exception:
        return []
    return days


def _prev_trade_day():
    """上一交易日 YYYYMMDD；交易日历接口都不可用时返回 None。"""
    today = today_str()
    before = [d for d in _trade_days_until_today(3) if d < today]
    if before:
        return before[-1]
    try:
        base = _fmt_day(get_trading_day(0))
        d = _fmt_day(get_trading_day(-1))
    except Exception:
        return None
    # 基准日滞后时 get_trading_day(-1) 会错位，此时不用
    return d if base == today and d and d < today else None


def params_age_days(p):
    """参数包滞后的交易日数：截止日与今天之间隔了几个交易日（不含两端）。

    截止日 = 上一交易日 → 0。优先用交易日历，取不到时按工作日计。
    """
    try:
        last = _fmt_day(p["last_data_date"])
        d = datetime.datetime.strptime(last, "%Y%m%d")
    except Exception:
        return 999
    today8 = today_str()
    if last >= today8:
        return 0
    days = _trade_days_until_today(STALE_DAYS + 3)
    if days:
        return len([x for x in days if last < x < today8])
    prev = _prev_trade_day()
    if prev and last >= prev:
        return 0
    today = datetime.datetime.strptime(today8, "%Y%m%d")
    n, cur = 0, d + datetime.timedelta(days=1)
    while cur < today:
        if cur.weekday() < 5:
            n += 1
        cur += datetime.timedelta(days=1)
    return n


def _row_day(r):
    dt = (r or {}).get("_dt")
    if dt is None:
        return None
    try:
        if hasattr(dt, "strftime"):
            return dt.strftime("%Y%m%d")
    except Exception:
        pass
    s = str(dt).replace("-", "").replace("/", "").replace(" ", "")[:8]
    return s if len(s) == 8 and s.isdigit() else None


def hist_closes_done(code, count=None):
    """已收盘日线 [(date, close)]，不含今日未完成 K。个股/ETF 用前复权。"""
    n = count or HIST_DAYS
    rows = hist_rows_adj(code, n, ("open", "high", "low", "close"))
    today = today_str()
    out = []
    for r in rows:
        d = _row_day(r)
        c = fnum(r.get("close"))
        if not d or d >= today or c <= 0:
            continue
        out.append((d, c))
    return out


def hist_bars_done(code, count=None):
    """已收盘日线 [(date, o,h,l,c)]，不含今日。"""
    n = count or HIST_DAYS
    rows = hist_rows(code, n, "1d", ("open", "high", "low", "close"))
    today = today_str()
    out = []
    for r in rows:
        d = _row_day(r)
        o, h, l, c = fnum(r.get("open")), fnum(r.get("high")), fnum(r.get("low")), fnum(r.get("close"))
        if not d or d >= today or c <= 0:
            continue
        out.append((d, o, h, l, c))
    return out


def eq_close_from_code_closes(code_closes, dates):
    """多票日收盘 → 等权收盘指数（起点100）。dates 升序；单日有效票 <3 跳过。"""
    level = 100.0
    out = []
    for i, d in enumerate(dates):
        if i == 0:
            continue
        dp = dates[i - 1]
        xs = []
        for series in code_closes:
            c, p = series.get(d), series.get(dp)
            if c and p:
                xs.append((c / p - 1.0) * 100.0)
        if len(xs) < 3:
            continue
        level *= 1.0 + (sum(xs) / len(xs)) / 100.0
        out.append(round(level, 4))
    return out


def w_themes_from_closes(sectors, closes_by_code, dates, lookback=5):
    """W 预警的潜力一级板块，对齐 _intraday_early_yang.py::last_unpierced。

    一级板块（板块名「-」前的部分）等权日涨幅在近 lookback 日内 ≥+2%，
    且之后累计涨跌没有跌穿那天的涨幅。返回 [[一级板块, 日期, 涨幅, 之后累计], ...]。
    """
    primary = {}
    for sec in sectors:
        name = str(sec.get("name") or "")
        key = name.split("-")[0] if "-" in name else name
        bucket = primary.setdefault(key, [])
        for c in sec.get("codes") or []:
            if c in closes_by_code and c not in bucket:
                bucket.append(c)
    n = len(dates)
    if n < 2:
        return []
    start = max(1, n - lookback)
    best = {}
    for key, codes in primary.items():
        rets = {}
        for i in range(start, n):
            xs = []
            for c in codes:
                s = closes_by_code[c]
                a, b = s.get(dates[i - 1]), s.get(dates[i])
                if a and b:
                    xs.append((b / a - 1.0) * 100.0)
            rets[i] = sum(xs) / len(xs) if len(xs) >= 3 else None
        for j in range(start, n):
            r = rets[j]
            if r is None or r < BOARD_RET_MIN:
                continue
            cum, ok = 1.0, True
            for k in range(j + 1, n):
                if rets[k] is None:
                    ok = False
                    break
                cum *= 1 + rets[k] / 100.0
            if not ok:
                continue
            after = (cum - 1) * 100.0
            if after > -r + 1e-9 and (key not in best or j > best[key][0]):
                best[key] = (j, r, after)
    return [[k, str(dates[j]), round(r, 2), round(a, 2)]
            for k, (j, r, a) in sorted(best.items(), key=lambda x: -x[1][1])]


def build_params_from_market(board):
    """用 board_map + get_history 现场合成与 daily_params 同结构的运行包。"""
    sectors_in = board.get("sectors") or []
    indices_in = board.get("indices") or []
    if not sectors_in:
        raise ValueError("board_map 无板块")

    # 个股收盘缓存
    stock_closes = {}   # code -> {date: close}
    stock_meta = {}
    etf_codes = []
    bj_excluded = []
    for sec in sectors_in:
        for m in sec.get("members") or []:
            code = m.get("code")
            if not code or code in stock_closes:
                continue
            if EXCLUDE_BJ and is_bj_code(code):
                if code not in bj_excluded:
                    bj_excluded.append(code)
                continue
            pairs = hist_closes_done(code)
            stock_closes[code] = {d: c for d, c in pairs}
            if pairs:
                stock_meta[code] = {
                    "name": m.get("name") or "",
                    "prev_close": round(pairs[-1][1], 3),
                    "fund_prev": None,
                    "amt_ratio_prev": None,
                }
        etf = sec.get("etf")
        if etf and etf not in etf_codes:
            etf_codes.append(etf)

    # 补全成员名到 meta（无行情的票不进 meta）
    for sec in sectors_in:
        for m in sec.get("members") or []:
            code = m.get("code")
            if code in stock_meta and not stock_meta[code].get("name"):
                stock_meta[code]["name"] = m.get("name") or ""

    # ETF
    etf_out = {}
    for code in etf_codes:
        pairs = hist_closes_done(code)
        if len(pairs) < 20:
            continue
        closes = [c for _, c in pairs]
        etf_out[code] = {
            "name": "",
            "close": round(closes[-1], 4),
            "ma5": round(sum(closes[-5:]) / 5.0, 4),
            "ma10": round(sum(closes[-10:]) / 10.0, 4),
            "ma20": round(sum(closes[-20:]) / 20.0, 4),
            "closes": [round(x, 4) for x in closes[-21:]],
            "pcts": [round((closes[i] / closes[i - 1] - 1) * 100, 3)
                     for i in range(max(1, len(closes) - 5), len(closes))],
        }
    for sec in sectors_in:
        ec = sec.get("etf")
        if ec in etf_out and sec.get("etf_name"):
            etf_out[ec]["name"] = sec.get("etf_name") or etf_out[ec]["name"]

    # 指数
    idx_out = {}
    idx_list = list(indices_in)
    for code, name in (("000001.SS", "上证指数"), ("399001.SZ", "深证成指")):
        if not any((x.get("code") == code) for x in idx_list):
            idx_list.append({"code": code, "name": name})
    trade_dates = []
    for ix in idx_list:
        code = ix.get("code")
        if not code:
            continue
        bars = hist_bars_done(code, HIST_DAYS)
        if len(bars) < 2:
            continue
        closes = [b[4] for b in bars]
        trade_dates = [b[0] for b in bars]  # 用最后写满的指数日历
        idx_out[code] = {
            "name": ix.get("name") or "",
            "closes": [round(x, 3) for x in closes[-21:]],
            "pcts": [round((closes[i] / closes[i - 1] - 1) * 100, 3)
                     for i in range(max(1, len(closes) - 6), len(closes))],
            "bars": [[d, round(o, 4), round(h, 4), round(l, 4), round(c, 4)]
                     for d, o, h, l, c in bars[-10:]],
        }

    # 板块等权
    sectors_out = []
    dropped = []
    # 交易日轴：优先指数，否则任意一只有足够历史的票
    if not trade_dates:
        for series in stock_closes.values():
            if len(series) >= 20:
                trade_dates = sorted(series.keys())
                break
    for sec in sectors_in:
        codes, nameseries = [], []
        for m in sec.get("members") or []:
            code = m.get("code")
            if code in stock_meta:
                codes.append(code)
                nameseries.append(stock_closes.get(code) or {})
            elif code and code in stock_closes:
                dropped.append(code)
        eq_closes = eq_close_from_code_closes(nameseries, trade_dates) if trade_dates else []
        # 近 5 日等权涨幅
        eq5 = []
        if len(trade_dates) >= 2:
            for i in range(max(1, len(trade_dates) - 5), len(trade_dates)):
                d, dp = trade_dates[i], trade_dates[i - 1]
                xs = []
                for series in nameseries:
                    c, p = series.get(d), series.get(dp)
                    if c and p:
                        xs.append((c / p - 1.0) * 100.0)
                eq5.append(round(sum(xs) / len(xs), 3) if len(xs) >= 3 else None)
        item = {
            "name": sec.get("name") or "",
            "codes": codes,
            "etf": sec.get("etf"),
            "etf_name": sec.get("etf_name") or "",
            "eq5": eq5,
        }
        if len(eq_closes) >= 20:
            item["eq_closes"] = eq_closes[-21:]
            item["ma20"] = round(sum(eq_closes[-20:]) / 20.0, 4)
        sectors_out.append(item)

    last = trade_dates[-1] if trade_dates else today_str()
    return {
        "schema": 1,
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_data_date": last,
        "source": "board_map+get_history",
        "counts": {
            "sectors": len(sectors_out),
            "stocks": len(stock_meta),
            "etf": len(etf_out),
        },
        "pool": {
            "source": board.get("source") or "board_map",
            "sectors": board.get("n_sectors") or len(sectors_out),
            "stocks": len(stock_meta),
            "sha1": board.get("sha1") or "",
            "dropped_no_quote": sorted(set(dropped)),
            "members": len(stock_closes),
            "bj_excluded": sorted(bj_excluded),
            "etf_missing": [c for c in etf_codes if c not in etf_out],
        },
        "w_themes": w_themes_from_closes(sectors_out, stock_closes, trade_dates),
        "trade_dates": [str(d) for d in trade_dates[-250:]],
        "index": idx_out,
        "sectors": sectors_out,
        "stocks": stock_meta,
        "etf": etf_out,
    }


def merge_fund_prev(params):
    """把昨净额比写入 stocks：优先 fund_ratio_yest，其次旧 daily_params。"""
    stocks = params.get("stocks") or {}
    yest = research_read_json(FUND_YEST_FILE) or {}
    ymap = yest.get("stocks") if isinstance(yest, dict) else {}
    if not isinstance(ymap, dict):
        ymap = {}
    # 日期校验：不得晚于今天（未来文件），不得早于参数包截止（陈旧落盘）。
    # 允许 date==今天：尾盘刚写入、当晚重启时仍应采用，供次日上穿判定。
    ydate = str((yest.get("date") if isinstance(yest, dict) else "") or "")
    ldd = str(params.get("last_data_date") or "")
    # initialize 阶段不查交易日历；盘前/盘中按上一交易日核对
    prev_day = None if STATE.get("in_init") else _prev_trade_day()
    floor = max(ldd, prev_day or "")
    if ymap and ydate and (ydate > today_str() or (floor and ydate < floor)):
        log.error("[启动] !! %s 日期 %s 与参数包截止 %s 不匹配（今天 %s），不采用"
                  % (FUND_YEST_FILE, ydate, ldd or "?", today_str()))
        ymap = {}
    n_y = 0
    for code, row in stocks.items():
        y = ymap.get(code) or {}
        if y.get("amt_ratio_prev") is not None:
            row["amt_ratio_prev"] = fnum(y.get("amt_ratio_prev"))
            row["fund_prev"] = None if y.get("fund_prev") is None else fnum(y.get("fund_prev"))
            n_y += 1
    if n_y:
        log.info("[启动] 昨净额比来自 %s：%d 只" % (FUND_YEST_FILE, n_y))
        return params
    # 冷启动：旧参数包
    try:
        old = load_params(quiet=True)
    except Exception:
        old = {}
    omap = old.get("stocks") or {}
    odd = str(old.get("last_data_date") or "")
    want = prev_day or ldd
    if omap and want and odd != want:
        log.info("[启动] %s 截止 %s，不是 %s，不采用其中的昨净额比"
                 % (PARAM_FILE, odd or "?", want))
        omap = {}
    if not omap:
        for row in stocks.values():
            row["amt_ratio_prev"] = None
            row["fund_prev"] = None
    n_o = 0
    for code, row in stocks.items():
        o = omap.get(code) or {}
        if o.get("amt_ratio_prev") is not None:
            row["amt_ratio_prev"] = fnum(o.get("amt_ratio_prev"))
            if o.get("fund_prev") is not None:
                row["fund_prev"] = fnum(o.get("fund_prev"))
            n_o += 1
    if n_o:
        log.info("[启动] 昨净额比冷启动自 %s：%d 只（仅兜底）" % (PARAM_FILE, n_o))
    else:
        log.info("[启动] 无昨净额比缓存；今日打股上穿条件可能全空，尾盘会落盘供明日用")
    return params


def save_fund_yest(snaps, params):
    """尾盘把当日 L2 主力净额比写入研究根，供次日 amt_ratio_prev。"""
    stocks = (params or {}).get("stocks") or {}
    out = {"date": today_str(), "stocks": {}, "source": "l2"}
    n, n_fb = 0, 0
    codes = list(stocks.keys())
    stopped_at = None
    for i, code in enumerate(codes):
        ck = out["date"] + "|" + code
        if stopped_at is None and _past_fund_deadline():
            stopped_at = i
        if stopped_at is not None and not STATE.get("l2_api_missing") \
                and ck not in (STATE.get("l2_cache") or {}):
            # 截止后不再拉逐笔，只取已有缓存或预拉兜底
            STATE.setdefault("l2_broken", {})[ck] = "paused"
            fund, src, r = None, "none", None
        else:
            fund, src = get_fund(code, snaps or {}, params or {})
            r = amt_ratio(code, (snaps or {}).get(code))
        sh = (STATE.get("l2_shadow") or {}).get(ck) or {}
        fb_at = None
        if (STATE.get("l2_broken") or {}).get(ck) == "paused":
            acc = (STATE.get("l2_acc") or {}).get(code) or {}
            at = acc.get("done_at") or ""
            if acc.get("day") == out["date"] and at >= L2_SAVE_FALLBACK_FROM:
                sh, f = _l2_result(acc)
                if f is not None:
                    fund, src, r, fb_at = f["net_yi"], "l2", f["ratio"], at
                    n_fb += 1
        extra = {"l2_rows": sh["rows"]} if sh.get("rows") else {}
        if fb_at:
            extra["l2_asof"] = fb_at
        if sh.get("order_ratio") is not None:
            extra["order_ratio_prev"] = round(sh["order_ratio"], 3)
            extra["order_fund_prev"] = round(sh["order_net_yi"], 3)
        if r is None and fund is None:
            if "order_ratio_prev" in extra:
                row = {"amt_ratio_prev": None, "fund_prev": None}
                row.update(extra)
                out["stocks"][code] = row
            continue
        if src not in ("l2", "snapshot"):
            # source=none 且无 ratio → 跳过；有 ratio 仍可写（离线兜底）
            if r is None:
                continue
        out["stocks"][code] = {
            "amt_ratio_prev": None if r is None else round(r, 3),
            "fund_prev": None if fund is None else round(fund, 3),
        }
        out["stocks"][code].update(extra)
        n += 1
        if (i + 1) % 50 == 0:
            log.info("[落盘] L2 进度 %d/%d（已写入 %d）" % (i + 1, len(codes), n))
    if stopped_at is not None:
        log.info("[落盘] 到 %s 停止拉取逐笔：已处理 %d/%d，剩余 %d 只只用已有数据"
                 % (FUND_YEST_DEADLINE, stopped_at, len(codes), len(codes) - stopped_at))
    if n <= 0:
        log.info("[落盘] 无可用 L2/兜底资金，跳过 %s" % FUND_YEST_FILE)
        return False
    ok = research_write_json(FUND_YEST_FILE, out)
    if ok:
        log.info("[落盘] %s 已写 %d 只（L2主力，供次日上穿判定）" % (FUND_YEST_FILE, n))
        n_sh = sum(1 for v in out["stocks"].values() if v.get("order_ratio_prev") is not None)
        if n_sh:
            log.info("[落盘] 另记委托归并对照口径 %d 只（order_ratio_prev，不参与判定）" % n_sh)
        nt = len(STATE.get("l2_truncated") or {})
        if nt:
            log.info("[落盘] 本日 L2 触及翻页上限 %d 只（单次上限约 %d 笔/票）；"
                     "仍偏多可再调大 L2_MAX_PAGES" % (nt, L2_PAGE * L2_MAX_PAGES))
        nf = len(STATE.get("l2_failed") or {})
        if nf:
            log.info("[落盘] 本日 L2 翻页失败 %d 只" % nf)
        if n_fb:
            log.info("[落盘] %d 只未拉完，改用 %s 之后的预拉数据（l2_asof 标记）"
                     % (n_fb, L2_SAVE_FALLBACK_FROM))
        no = len(STATE.get("l2_timeout") or {})
        if no:
            log.info("[落盘] 本日 L2 拉取超时 %d 只" % no)
    return ok


def _past_fund_deadline():
    """实盘/模拟盘：本机时间是否已过 FUND_YEST_DEADLINE；回测不设限。"""
    if _engine_is_backtest() is True:
        return False
    try:
        now = datetime.datetime.now().strftime("%H:%M:%S")
    except Exception:
        return False
    return now >= FUND_YEST_DEADLINE


def params_usable(p):
    """参数包是否可交易：须有个股且至少一块板有 eq_closes（MA20）。"""
    if not p or not isinstance(p, dict):
        return False
    if len(p.get("stocks") or {}) <= 0:
        return False
    eq_n = sum(1 for s in (p.get("sectors") or []) if s.get("eq_closes"))
    return eq_n > 0


def bootstrap_params():
    """启动装载：initialize 禁 get_history → 只读 daily_params 冷启动；
    有 board_map 则标记 need_market_rebuild，before_trading_start 再行情自建。"""
    board = load_board_map()
    STATE["board_map"] = board
    if board:
        STATE["need_market_rebuild"] = True
        log.info("[启动] 已载入 board_map（%d 板块 / universe %s）；"
                 "行情自建在盘前准备阶段进行（initialize 禁 get_history）"
                 % (len(board.get("sectors") or []),
                    board.get("n_universe") or "?"))
    else:
        STATE["need_market_rebuild"] = False
        log.error("[启动] !! 未找到 board_map.json（研究根或 upload_files/）。"
                  "请上传 ptrade/out/board_map.json；本次仅 daily_params 兜底")
    p = load_params()
    p = merge_fund_prev(p)
    if not params_usable(p):
        log.error("[启动] !! daily_params 不可用（无个股或 MA20 全空）。"
                  "请上传含 eq_closes 的新包")
    else:
        eq_n = sum(1 for s in (p.get("sectors") or []) if s.get("eq_closes"))
        log.info("[启动] 已用 daily_params 冷启动：板块 %d / 个股 %d / MA20 %d/%d"
                 % (len(p.get("sectors") or []), len(p.get("stocks") or {}),
                    eq_n, len(p.get("sectors") or [])))
    return p, "file"


def ensure_market_params():
    """盘中：board_map + get_history 合成成功则替换冷启动包。返回是否已替换。"""
    if not STATE.get("need_market_rebuild"):
        return False
    board = STATE.get("board_map") or load_board_map()
    if not board:
        STATE["need_market_rebuild"] = False
        return False
    # 全池 get_history 很慢：每天最多试 2 次，失败就用现有包，避免每个时点（含 14:45）都重扫
    tries = int(STATE.get("rebuild_tries") or 0)
    if tries >= 2:
        return False
    STATE["rebuild_tries"] = tries + 1
    # 清掉 initialize 封锁标记，允许本轮真正拉行情
    STATE["hist_blocked"] = False
    STATE["hist_block_logged"] = False
    try:
        p = build_params_from_market(board)
    except Exception as e:
        log.error("[行情自建] 失败：%s（保留现有参数包）" % e)
        return False
    if STATE.get("hist_blocked"):
        # 仍处禁区（极少见：误在 init 调用）
        return False
    if not params_usable(p):
        log.error("[行情自建] 结果不可用（个股/MA20 为空），保留 daily_params")
        return False
    pool = p.get("pool") or {}
    bj = pool.get("bj_excluded") or []
    if bj:
        log.info("[行情自建] 已剔除北交所 %d 只：%s" % (len(bj), "、".join(bj)))
    dropped = pool.get("dropped_no_quote") or []
    total = int(pool.get("members") or 0)
    if dropped:
        log.info("[行情自建] 无行情未纳入 %d/%d 只：%s"
                 % (len(dropped), total, "、".join(dropped[:20])
                    + ("…" if len(dropped) > 20 else "")))
    if pool.get("etf_missing"):
        log.info("[行情自建] ETF 日线不足 20 日未纳入：%s" % "、".join(pool["etf_missing"]))
    idx_missing = [c for c in ("000001.SS", "399001.SZ") if c not in (p.get("index") or {})]
    too_many = total > 0 and len(dropped) > total * REBUILD_MAX_DROP
    if (too_many or idx_missing) and params_usable(STATE.get("params")):
        log.error("[行情自建] 数据不全（缺个股 %d/%d，缺指数 %s），保留现有参数包"
                  % (len(dropped), total, "、".join(idx_missing) or "无"))
        return False
    cur = STATE.get("params")
    if params_usable(cur) and str(p.get("last_data_date") or "") < str(cur.get("last_data_date") or ""):
        log.error("[行情自建] 日线截止 %s 早于现有参数包 %s，保留现有参数包"
                  % (p.get("last_data_date"), cur.get("last_data_date")))
        return False
    p = merge_fund_prev(p)
    STATE["params"] = p
    try:
        g.params = p
    except Exception:
        pass
    STATE["need_market_rebuild"] = False
    eq_n = sum(1 for s in (p.get("sectors") or []) if s.get("eq_closes"))
    log.info("[行情自建] 已用 board_map + get_history 替换参数包："
             "截止 %s，板块 %d / 个股 %d / ETF %d，MA20 %d/%d"
             % (p.get("last_data_date"), len(p.get("sectors") or []),
                len(p.get("stocks") or {}), len(p.get("etf") or {}),
                eq_n, len(p.get("sectors") or [])))
    try:
        refresh_buy_blocked()
    except Exception as e:
        log.error("[行情自建] 重算禁买失败：%s" % e)
    return True


# ═══════════════════════════════════════════════════════════════════════════
# 行情适配层（不同 Ptrade 版本返回结构不同，这里统一成 dict / list）
# ═══════════════════════════════════════════════════════════════════════════

def get_snaps(codes):
    """批量快照 → {code: dict}。取不到就跳过，不抛异常。

    回测里 get_snapshot 常缺失或空返回：缺的代码用 get_history 拼当日 OHLC，
    与 14:00 早判 idx_live_bar 同一条分钟/日线路径。实盘仍只认快照。
    """
    out = {}
    if not codes:
        return out
    codes = list(codes)
    backtest = _engine_is_backtest() is True
    try:
        res = get_snapshot(codes)
    except Exception as e:
        if backtest:
            if not STATE.get("_bt_snap_fail_logged"):
                STATE["_bt_snap_fail_logged"] = True
                log.info("[回测行情] get_snapshot 不可用，5分钟路径改用 get_history OHLC")
        else:
            log.error("get_snapshot 失败：%s" % e)
        res = None
    stale = []
    if isinstance(res, dict):
        for c in codes:
            v = res.get(c)
            if isinstance(v, dict):
                if snap_is_today(v):
                    out[c] = v
                else:
                    stale.append(c)
    if stale and STATE.get("stale_snap_day") != today_str():
        STATE["stale_snap_day"] = today_str()
        log.info("[行情] %d 只快照不是今天的，已忽略：%s"
                 % (len(stale), "、".join(stale[:8])))
    if backtest:
        _backtest_fill_history_snaps(out, codes)
    return out


def snap_is_today(s):
    """快照时间戳不是今天 → False；没有时间戳时不拦截。"""
    ts = pick(s, ("hsTimeStamp",))
    try:
        ts = "%d" % int(float(ts)) if ts else ""
    except Exception:
        ts = ""
    return not (len(ts) >= 14 and ts.startswith("20") and ts[:8] != today_str())


def bar_from_snap(s, prev_close_hint=None, abs_body=False):
    """快照 → 当日 K 线指标（统一百分数口径，与本地脚本一致）。

    abs_body=True 用于指数：上影÷实体取 |实体|（与早判脚本口径一致）。
    """
    if not s:
        return None
    o = num(pick(s, ("open_px", "open", "open_price")))
    h = num(pick(s, ("high_px", "high", "high_price")))
    l = num(pick(s, ("low_px", "low", "low_price")))
    c = num(pick(s, ("last_px", "last", "close", "price")))
    pc = num(pick(s, ("preclose_px", "preclose", "prev_close", "yesterday_close")),
             prev_close_hint)
    if not o or not c or not pc:
        return None
    ret = (c / pc - 1) * 100
    body = (c - o) / pc * 100
    upper = (h - max(o, c)) / pc * 100 if h else 0.0
    lower = (min(o, c) - l) / pc * 100 if l else 0.0
    den = abs(body) if abs_body else body
    uob = (upper / den) if den > 1e-9 else (999.0 if upper > 0 else 0.0)
    return {
        "o": o, "h": h, "l": l, "c": c, "pc": pc,
        "up_px": num(pick(s, ("up_px", "high_limit"))),
        "ret": ret, "body": body, "upper": upper, "lower": lower, "uob": uob,
        "yang": (c - o) > 0,
        "bounce": (c - l) / pc * 100 if l else 0.0,
        "above_open": (c / o - 1) * 100,
    }


def _snap_fund_amt(s):
    """离线自测兜底：快照金额字段（元）→ 净额亿元。不用内外盘量。"""
    if not s:
        return None
    buy = num(pick(s, FUND_BUY_AMT_FIELDS))
    sell = num(pick(s, FUND_SELL_AMT_FIELDS))
    if buy is None or sell is None:
        return None
    return (buy - sell) / 1e8


def _is_buy_side(v):
    """PTrade 逐笔：1/B=主动买，0/S=主动卖；2=借入、3=出借不计入。"""
    s = str(v).strip().upper()
    if s in ("B", "BUY", "买", "买入"):
        return True
    if s in ("S", "SELL", "卖", "卖出"):
        return False
    try:
        iv = int(float(v))
        if iv == 1:
            return True
        if iv == 0:
            return False
    except Exception:
        pass
    return None


def _detect_tx_fields(sample):
    """探测逐笔价格/数量/金额/方向/成交编号字段。

    注意：不可把 business_amount（成交量）模糊匹配成金额；
    PTrade 逐笔通常无现成金额字段，用 hq_px × business_amount。
    """
    if not sample:
        return {}
    keys = {str(k).lower(): k for k in sample.keys()}

    def _exact(*cands):
        for c in cands:
            if c in keys:
                return keys[c]
        return None

    def _fuzzy(*cands):
        hit = _exact(*cands)
        if hit is not None:
            return hit
        for lk, orig in keys.items():
            for c in cands:
                if c in lk:
                    return orig
        return None

    amt = _exact("business_balance", "turnover", "business_turnover",
                 "value", "balance")
    # 避免 amount ⊆ business_amount
    if amt is None and "amount" in keys and "business_amount" not in keys:
        amt = keys["amount"]
    return {
        "px": _fuzzy("hq_px", "price", "business_price", "last_px") or _exact("px"),
        "qty": _exact("business_amount", "qty", "volume", "business_qty"),
        "amt": amt,
        "bs": _fuzzy("business_direction", "bsflag", "bs_flag", "direction", "side"),
        "idx": _fuzzy("trade_index", "business_index") or _exact("index", "seq"),
        "flag": _exact("trans_flag", "flag"),
        "buy_no": _exact("buy_no"),
        "sell_no": _exact("sell_no"),
    }


def _parse_l2_raw(raw, code):
    """get_individual_transaction 结果 → (list[dict], field_names|None)。"""
    if raw is None:
        return [], None
    field_names = None
    data = raw
    if isinstance(raw, dict):
        field_names = raw.get("fields")
        if code in raw:
            data = raw[code]
        else:
            for k, v in raw.items():
                if k == "fields":
                    continue
                data = v
                break
    try:
        if hasattr(data, "to_dict"):
            return data.to_dict("records"), field_names
    except Exception:
        pass
    if isinstance(data, list) and data:
        if isinstance(data[0], dict):
            return data, field_names
        if field_names and isinstance(data[0], (list, tuple)):
            out = []
            n = len(field_names)
            for row in data:
                if row is None:
                    continue
                try:
                    out.append(dict(zip(field_names, list(row)[:n])))
                except Exception:
                    pass
            return out, field_names
    if isinstance(data, dict) and data:
        # 兼容列式字典 {field: [v1, v2, ...]}
        vals = list(data.values())
        if vals and all(isinstance(v, (list, tuple)) for v in vals[:5]):
            n = min(len(v) for v in vals if isinstance(v, (list, tuple)))
            if n > 0:
                ks = [k for k, v in data.items() if isinstance(v, (list, tuple))]
                return [{k: data[k][i] for k in ks} for i in range(n)], ks
        if not any(isinstance(v, (list, dict)) for v in vals[:5]):
            return [data], field_names
    return [], field_names


def _call_l2_tx(code, count, pos, search_direction=1):
    """调用 L2 逐笔；API 不存在返回 'noapi'；失败返回 None。

    回测里该函数可能仍存在、平台只告警：一律当 API 缺失，避免每档重探和 14:45 全池告警。
    """
    if _engine_is_backtest() is True:
        return "noapi"
    d = int(search_direction)
    try:
        return get_individual_transaction(
            [code], data_count=int(count), start_pos=int(pos),
            search_direction=d, is_dict=True)
    except NameError:
        return "noapi"
    except TypeError:
        try:
            return get_individual_transaction(code, int(count), int(pos), d, True)
        except NameError:
            return "noapi"
        except Exception:
            return None
    except Exception:
        return None


def _l2_page(code, pos, d, count=None):
    """取一页逐笔，失败重试。返回 list（可为空）/ None（失败）/ 'noapi'。"""
    for _try in range(L2_RETRIES + 1):
        raw = _call_l2_tx(code, count or L2_PAGE, pos, search_direction=d)
        if raw == "noapi":
            return "noapi"
        if raw is None:
            continue
        chunk, _fn = _parse_l2_raw(raw, code)
        if chunk and not STATE.get("l2_fields"):
            STATE["l2_fields"] = _detect_tx_fields(chunk[0])
        return chunk
    return None


def _l2_seq(r):
    """逐笔先后顺序：成交编号；缺失返回 None。"""
    k = (STATE.get("l2_fields") or {}).get("idx")
    if k is None or r.get(k) is None:
        return None
    try:
        return int(float(r.get(k)))
    except Exception:
        return None


def _l2_direction(code):
    """确认当日翻页方向 → (d, oldest_first) / None（暂无数据）/ 'noapi'。"""
    cur = STATE.get("l2_dir")
    if cur:
        return cur
    fallback, sure = None, False
    for probe in (L2_PROBE_CODE, code):
        for d in L2_SEARCH_DIRECTIONS:
            first = _l2_page(probe, 0, d)
            if first == "noapi":
                return "noapi"
            if not first:
                continue
            if fallback is None:
                fallback = (d, False)
            if len(first) < L2_PAGE:
                continue
            second = _l2_page(probe, L2_PAGE, d)
            if not isinstance(second, list) or not second:
                continue
            a = [k for k in (_l2_seq(r) for r in first) if k is not None]
            c = [k for k in (_l2_seq(r) for r in second) if k is not None]
            if not a or not c or max(a) == min(a):
                continue
            if min(c) <= max(a) and max(c) >= min(a):
                continue
            sure = True
            if min(c) > max(a):
                STATE["l2_dir"] = (d, True)
                log.info("[资金流] 逐笔按方向 %d 从早到晚增量累计" % d)
                return STATE["l2_dir"]
        if sure:
            break
    if fallback and sure:
        STATE["l2_dir"] = fallback
        log.info("[资金流] 未确认从早到晚的翻页方向，改用方向 %d 每次全量拉取" % fallback[0])
    return fallback


def _l2_new_acc():
    return {"day": today_str(), "pos": 0, "last": None, "n": 0,
            "buy": 0.0, "sell": 0.0, "n_used": 0,
            "obuy": 0.0, "osell": 0.0, "run": None}


def _l2_close_run(acc):
    run = acc["run"]
    if run and run[2] >= L2_BIG:
        acc["obuy" if run[0] else "osell"] += run[2]
    acc["run"] = None


def _l2_consume(acc, rows):
    """把按时间正序的逐笔累加进 acc。旧口径按单笔，对照口径按主动委托单号归并。"""
    f = STATE.get("l2_fields") or {}
    flag_k, px_k, qty_k = f.get("flag"), f.get("px"), f.get("qty")
    amt_k, bs_k = f.get("amt"), f.get("bs")
    if amt_k and amt_k == qty_k:
        amt_k = None
    bno, sno = f.get("buy_no"), f.get("sell_no")
    for r in rows:
        acc["n"] += 1
        if flag_k is not None:
            try:
                if int(float(r.get(flag_k) or 0)) == 1:
                    continue
            except Exception:
                pass
        amt = fnum(r.get(amt_k)) if amt_k else 0.0
        if amt <= 0:
            px = fnum(r.get(px_k)) if px_k else 0.0
            qty = fnum(r.get(qty_k)) if qty_k else 0.0
            if px > 0 and qty > 0:
                amt = px * qty
        if amt <= 0:
            continue
        side = _is_buy_side(r.get(bs_k)) if bs_k else None
        if side is None:
            continue
        if amt >= L2_BIG:
            acc["n_used"] += 1
            acc["buy" if side else "sell"] += amt
        if bno and sno:
            oid = r.get(bno if side else sno)
            if not oid or oid == "0":
                continue
            run = acc["run"]
            if run is not None and run[0] == side and run[1] == oid:
                run[2] += amt
            else:
                _l2_close_run(acc)
                acc["run"] = [side, oid, amt]


def _l2_advance(code, d, acc, deadline=None, prefetch=False):
    """从 acc['pos'] 续拉。返回 'done' / 'paused' / 'limit' / 'fail'。"""
    for _page in range(L2_MAX_PAGES):
        if deadline is not None and ((prefetch and STATE.get("l2_task_busy"))
                                     or datetime.datetime.now() >= deadline):
            return "paused"
        if acc["pos"] > 0:
            raw = _call_l2_tx(code, L2_PAGE, acc["pos"], search_direction=d)
            if raw == "noapi":
                return "fail"
            chunk = None if raw is None else _parse_l2_raw(raw, code)[0]
        else:
            chunk = _l2_page(code, 0, d)
        if chunk is None:
            # 部分柜台对越界位置返回 None：回退一条确认是否已到末尾
            if acc["pos"] <= 0:
                return "done"
            tail = _l2_page(code, acc["pos"] - 1, d, count=2)
            if not isinstance(tail, list) or not tail:
                return "fail"
            seqs = [_l2_seq(r) for r in tail]
            if acc["last"] is not None and all(k is not None and k <= acc["last"] for k in seqs):
                return "done"
            chunk = _l2_page(code, acc["pos"], d)
            if not isinstance(chunk, list):
                return "fail"
        if chunk == "noapi":
            return "fail"
        if not chunk:
            return "done"
        fresh = []
        last = acc["last"]
        k0, k1 = _l2_seq(chunk[0]), _l2_seq(chunk[-1])
        if k0 is not None and k1 is not None and k0 > k1:
            chunk = sorted(chunk, key=lambda r: _l2_seq(r) or 0)
        for r in chunk:
            k = _l2_seq(r)
            if k is not None:
                if last is not None and k <= last:
                    continue
                last = k
            fresh.append(r)
        acc["last"] = last
        acc["pos"] += len(chunk)
        _l2_consume(acc, fresh)
        if len(chunk) < L2_PAGE:
            return "done"
        if not fresh:
            # 翻页位置不生效，拿到的是重复页
            return "fail"
    return "limit"


def _l2_fetch_all(code, d, deadline=None):
    """方向无法确认时的全量拉取，按成交编号排成正序后累计。"""
    rows, seen, pos, status = [], set(), 0, "limit"
    for _page in range(L2_MAX_PAGES):
        if deadline is not None and datetime.datetime.now() >= deadline:
            return None, "paused"
        chunk = _l2_page(code, pos, d)
        if chunk is None:
            if pos == 0:
                status = "done"
                break
            if pos > 0:
                tail = _l2_page(code, pos - 1, d, count=2)
                if isinstance(tail, list) and tail and all(_l2_seq(r) in seen for r in tail):
                    status = "done"
                    break
            return None, "fail"
        if chunk == "noapi":
            return None, "fail"
        if not chunk:
            status = "done"
            break
        added = 0
        for r in chunk:
            k = _l2_seq(r)
            if k is not None:
                if k in seen:
                    continue
                seen.add(k)
            rows.append(r)
            added += 1
        pos += len(chunk)
        if len(chunk) < L2_PAGE:
            status = "done"
            break
        if not added:
            return None, "fail"
    rows.sort(key=lambda r: _l2_seq(r) or 0)
    acc = _l2_new_acc()
    _l2_consume(acc, rows)
    return acc, status


def _l2_update(code, deadline=None, prefetch=False):
    """把单票逐笔累计推进到当前。返回 (acc, status)。"""
    if deadline is not None and datetime.datetime.now() >= deadline:
        return None, "paused"
    dirn = _l2_direction(code)
    if dirn == "noapi":
        return None, "noapi"
    if dirn is None:
        return None, "empty"
    d, oldest_first = dirn
    if not oldest_first:
        if prefetch:
            return None, "paused"
        return _l2_fetch_all(code, d, deadline)
    store = STATE.setdefault("l2_acc", {})
    base = store.get(code)
    if base is None or base.get("day") != today_str():
        base = _l2_new_acc()
        store[code] = base
    # 在副本上推进，避免 handle_data 与定时任务同时改同一份累计
    acc = dict(base)
    acc["run"] = list(base["run"]) if base["run"] else None
    status = _l2_advance(code, d, acc, deadline, prefetch)
    if status == "done":
        acc["done_at"] = datetime.datetime.now().strftime("%H:%M")
    cur = store.get(code)
    if cur is base or (cur is not None and cur.get("day") == acc["day"]
                       and (acc["pos"] > cur.get("pos", 0)
                            or (acc["pos"] == cur.get("pos", 0) and status == "done"))):
        store[code] = acc
    if not prefetch and status == "done" and acc["n"] <= 0:
        # 个别股票只在另一个方向有数据时，沿用旧的全量拉取兜底
        for alt in L2_SEARCH_DIRECTIONS:
            if alt != d:
                other, st = _l2_fetch_all(code, alt, deadline)
                if st == "paused":
                    return None, st
                if other is not None and other["n"] > 0:
                    return other, st
    return acc, status


def _l2_note(kind, code, msg):
    book = STATE.setdefault(kind, {})
    key = today_str() + "|" + code
    if key in book:
        return
    book[key] = True
    if len(book) <= 3:
        log.info(msg)
    elif len(book) == 4:
        log.info("[资金流] 同类情况还有多只，详见尾盘落盘汇总")


def aggregate_l2_fund(code):
    """L2 逐笔 → 主力(大单+特大单)字典；失败返回 None。

    返回: {buy, sell, net, total, ratio, net_yi, n}，金额单位元，net_yi 为亿元。
    另附对照口径 order_net_yi / order_ratio（按主动委托单号归并），不参与判定。
    仅 l2_api_missing 时短路；pending 仍尝试拉取，拉到即升为 fund_mode=l2。
    """
    day = today_str()
    ck = "%s|%s" % (day, code)
    cache = STATE.setdefault("l2_cache", {})
    if ck in cache:
        return cache[ck]

    if STATE.get("l2_api_missing"):
        cache[ck] = None
        return None

    acc, status = _l2_update(code, STATE.get("l2_deadline"))
    if status == "noapi":
        STATE["l2_api_missing"] = True
        STATE["fund_mode"] = "none"
        cache[ck] = None
        return None
    if status in ("fail", "paused"):
        if STATE.get("fund_mode") == "l2":
            if status == "fail":
                _l2_note("l2_failed", code,
                         "[资金流] %s 逐笔翻页失败，该股本时点资金流记为不可用" % code)
            else:
                _l2_note("l2_timeout", code,
                         "[资金流] %s 逐笔拉取超出本时点时限，该股资金流记为不可用" % code)
            STATE.setdefault("l2_broken", {})[ck] = status
            cache[ck] = None
        return None
    if acc is None or acc["n"] <= 0:
        # pending：不缓存永久失败，便于盘中重探后再取；已确认 l2 才缓存空
        if STATE.get("fund_mode") == "l2":
            cache[ck] = None
        return None
    if status == "limit":
        _l2_note("l2_truncated", code,
                 "[资金流] %s 单次续拉超过 %d 笔被截断，主力净额只覆盖部分成交"
                 % (code, L2_PAGE * L2_MAX_PAGES))

    if STATE.get("fund_mode") != "l2":
        STATE["fund_mode"] = "l2"
        log.info("[资金流] 盘中拉到 L2 逐笔 → FUND_MODE=l2")

    shadow, out = _l2_result(acc)
    STATE.setdefault("l2_shadow", {})[ck] = shadow
    cache[ck] = out
    return out


def _l2_result(acc):
    """累计状态 → (对照口径, 主力资金字典或 None)。"""
    obuy, osell = acc["obuy"], acc["osell"]
    run = acc["run"]
    if run and run[2] >= L2_BIG:
        if run[0]:
            obuy += run[2]
        else:
            osell += run[2]
    ototal = obuy + osell
    shadow = {
        "order_net_yi": (obuy - osell) / 1e8 if ototal > 0 else None,
        "order_ratio": (obuy - osell) / ototal * 100.0 if ototal > 0 else None,
        "rows": acc["n"],
    }
    buy_big, sell_big, n_used = acc["buy"], acc["sell"], acc["n_used"]
    if n_used <= 0 and buy_big + sell_big <= 0:
        return shadow, None
    total = buy_big + sell_big
    net = buy_big - sell_big
    out = {
        "buy": buy_big, "sell": sell_big, "net": net, "total": total,
        "ratio": (net / total * 100.0) if total > 0 else None,
        "net_yi": net / 1e8,
        "n": n_used,
    }
    out.update(shadow)
    return shadow, out


def l2_prefetch(hm):
    """分钟级预拉逐笔：轮流推进股票池，摊薄 14:00 / 14:45 的拉取量。"""
    if _engine_is_backtest() is True:
        return
    if STATE.get("l2_api_missing") or STATE.get("l2_task_busy"):
        return
    if hm in FUSION_SCHEDULE_HHMM or hm == "14:44":
        return
    if STATE.get("fund_mode") != "l2":
        # 开盘后每 5 分钟静默探一次，探到再正式确认
        if hm[-1] not in ("1", "6"):
            return
        hit = False
        for d in L2_SEARCH_DIRECTIONS:
            raw = _call_l2_tx(L2_PROBE_CODE, 50, 0, search_direction=d)
            if raw == "noapi":
                return
            if _parse_l2_raw(raw, L2_PROBE_CODE)[0]:
                hit = True
                break
        if not hit or not probe_l2("预拉"):
            return
    p = STATE.get("params") or {}
    codes = list(dict.fromkeys(
        c for sec in p.get("sectors") or [] for c in sec.get("codes") or []
        if not str(c).endswith(".BJ")))
    if not codes:
        return
    dirn = _l2_direction(codes[0])
    if not isinstance(dirn, tuple) or not dirn[1]:
        return
    start = datetime.datetime.now()
    deadline = start + datetime.timedelta(seconds=L2_PREFETCH_SEC)
    # 持仓板块优先，最多占一半时间，保证尾盘卖出用到的资金流先拉齐
    held = []
    for pos in list((STATE.get("positions") or {}).values()):
        sec = find_sector(pos, p.get("sectors") or [])
        for c in (sec or {}).get("codes") or []:
            if c not in held and not str(c).endswith(".BJ"):
                held.append(c)
    if held:
        held_end = start + datetime.timedelta(seconds=L2_PREFETCH_SEC / 2.0)
        j = int(STATE.get("l2_held_cursor") or 0) % len(held)
        for _k in range(len(held)):
            _acc, status = _l2_update(held[j], held_end, True)
            if status in ("paused", "noapi", "empty"):
                break
            j = (j + 1) % len(held)
        STATE["l2_held_cursor"] = j
    i = int(STATE.get("l2_cursor") or 0) % len(codes)
    for _k in range(len(codes)):
        if STATE.get("l2_task_busy") or datetime.datetime.now() >= deadline:
            break
        _acc, status = _l2_update(codes[i], deadline, True)
        if status == "paused":
            break
        i = (i + 1) % len(codes)
        if status in ("noapi", "empty"):
            break
    STATE["l2_cursor"] = i
    n_run = int(STATE.get("l2_prefetch_runs") or 0)
    STATE["l2_prefetch_runs"] = n_run + 1
    if n_run % 30 == 0:
        store = STATE.get("l2_acc") or {}
        done = [store[c] for c in codes if c in store]
        log.info("[资金流] 预拉进度 %s：已覆盖 %d/%d 只，累计 %d 笔"
                 % (hm, len(done), len(codes), sum(a.get("n", 0) for a in done)))


def _mark_backtest_l2_unavailable(label="回测"):
    """回测把 get_individual_transaction 视为不可用，即使函数存在且平台只告警。"""
    STATE["fund_mode"] = "none"
    STATE["l2_api_missing"] = True
    if STATE.get("_bt_l2_missing_logged") != today_str():
        STATE["_bt_l2_missing_logged"] = today_str()
        log.info("[%s] 回测不支持 get_individual_transaction → FUND_MODE=none"
                 "（买入路径按 BACKTEST_L2_BUY_PASS 放行；不再每档重探）" % label)


def probe_l2(label="启动"):
    """探针：能拉到逐笔 → fund_mode=l2。

    initialize 空返回不锁死（→ pending），盘中 ensure_l2 可重探。
    仅 API 不存在（noapi）才设 l2_api_missing / fund_mode=none。
    回测直接视为 API 缺失，不调用、不重探。
    返回 True=已确认 l2。
    """
    if _engine_is_backtest() is True:
        _mark_backtest_l2_unavailable(label)
        return False
    STATE["l2_cache"] = {}
    STATE["l2_shadow"] = {}
    STATE["l2_broken"] = {}
    STATE["l2_fields"] = {}
    try:
        for d in L2_SEARCH_DIRECTIONS:
            raw = _call_l2_tx(L2_PROBE_CODE, 50, 0, search_direction=d)
            if raw == "noapi":
                STATE["fund_mode"] = "none"
                STATE["l2_api_missing"] = True
                log.info("[%s] 无 get_individual_transaction → FUND_MODE=none"
                         "（离线自测可用快照金额兜底；实盘请用交易端+L2权限）"
                         % label)
                return False
            rows, _fn = _parse_l2_raw(raw, L2_PROBE_CODE)
            if rows:
                STATE["l2_fields"] = _detect_tx_fields(rows[0])
                STATE["fund_mode"] = "l2"
                STATE["l2_api_missing"] = False
                log.info("[%s] FUND_MODE=l2｜探针 %s 方向=%d 逐笔 %d 条｜字段 %s｜大单≥%.0f元"
                         % (label, L2_PROBE_CODE, d, len(rows),
                            STATE["l2_fields"], L2_BIG))
                return True
    except Exception as e:
        log.error("[%s] L2 探针异常：%s" % (label, e))
    # API 在但暂无逐笔（开盘前 / 柜台未就绪）→ pending，不锁死整天
    STATE["fund_mode"] = "pending"
    STATE["l2_api_missing"] = False
    log.info("[%s] L2 暂无逐笔 → FUND_MODE=pending（不锁死；盘中定时任务将重探；"
             "未确认前硬门槛仍按 fund 不可用，不拿昨日顶替）" % label)
    return False


def ensure_l2(label):
    """盘中确保 L2：每个时点清空逐笔缓存，避免 10:30 净额/空结果锁到 14:45。

    已是 l2 → 只清缓存后返回；API 缺失不重试；pending 再探。
    回测不重探，直接按 L2 缺失。
    """
    if _engine_is_backtest() is True:
        _mark_backtest_l2_unavailable(label)
        return False
    STATE["l2_cache"] = {}
    STATE["l2_shadow"] = {}
    STATE["l2_broken"] = {}
    if STATE.get("l2_api_missing"):
        return False
    if STATE.get("fund_mode") == "l2":
        return True
    return probe_l2(label)


def snap_fund(s):
    """兼容旧调用：仅快照金额兜底（亿元）。"""
    return _snap_fund_amt(s)


def get_fund(code, snaps, params):
    """个股当日主力净额（亿元）。

    优先 L2 逐笔大单+特大单；L2 失败不顶替。
    仅 l2_api_missing（无 L2 API）时允许快照金额字段兜底（离线自测）。
    pending 不走快照，等盘中重探。
    返回 (fund, source)：source ∈ l2 / snapshot / none
    """
    f = aggregate_l2_fund(code)
    if f is not None:
        if STATE["fund_src"] != "l2":
            STATE["fund_src"] = "l2"
            log.info("[资金流] 使用 L2 逐笔聚合主力净额"
                     "（大单+特大单≥%.0f元，买−卖，亿元）" % L2_BIG)
        return f["net_yi"], "l2"

    ck = today_str() + "|" + code
    if (not STATE.get("l2_api_missing") and not str(code).endswith(".BJ")
            and ck not in (STATE.get("l2_shadow") or {})
            and ck not in (STATE.get("l2_broken") or {})):
        s = (snaps or {}).get(code)
        vol = fnum(pick(s, ("business_amount", "volume")))
        if vol > 0 and snap_is_today(s):
            # 快照有成交却一笔逐笔都没拉到 → 记为取数失败
            STATE.setdefault("l2_broken", {})[ck] = "fail"
            _l2_note("l2_failed", code,
                     "[资金流] %s 快照有成交但未拉到逐笔，该股本时点资金流记为不可用" % code)

    if STATE.get("l2_api_missing") and not _is_live():
        v = _snap_fund_amt((snaps or {}).get(code))
        if v is not None:
            if STATE["fund_src"] != "snapshot":
                STATE["fund_src"] = "snapshot"
                log.info("[资金流] L2 API 不可用，使用快照金额字段兜底（仅离线自测）")
            return v, "snapshot"

    prev = ((params.get("stocks") or {}).get(code) or {}).get("fund_prev")
    if prev is not None and not STATE.get("fund_none_warned"):
        STATE["fund_none_warned"] = True
        log.info("[资金流] L2/快照均无当日主力；参数包有昨日 fund，"
                 "按定稿不顶替、不计入判定（source=none）")
    return None, "none"


def hist_rows_adj(code, count, fields):
    """个股/ETF 日线：前复权；取不到时退回不复权。"""
    rows = hist_rows(code, count, "1d", fields, fq=HIST_FQ)
    if HIST_FQ and not STATE.get("hist_blocked") and not any(
            fnum(r.get("close")) > 0 for r in rows):
        rows = hist_rows(code, count, "1d", fields)
    return rows


def hist_rows(code, count, freq, fields, fq=None, quiet=False):
    """历史 K 线 → [{field: value}]，遇到任何异常返回 []。"""
    try:
        res = get_history(count, freq, list(fields), code, fq=fq, include=True)
    except Exception as e:
        msg = str(e)
        # PTrade：initialize 阶段禁止 get_history，整池刷几百条 ERROR 无意义
        if ("程序初始化" in msg) or ("初始化" in msg and "get_history" in msg):
            STATE["hist_blocked"] = True
            if not STATE.get("hist_block_logged"):
                STATE["hist_block_logged"] = True
                log.error("get_history 不可用（程序初始化阶段）→ 用 daily_params 冷启动；"
                          "盘中定时任务将重试 board_map 行情自建")
            return []
        if not quiet:
            log.error("get_history(%s,%s) 失败：%s" % (code, freq, e))
        return []
    df = res
    if isinstance(res, dict):
        df = res.get(code)
        if df is None and len(res) == 1:
            df = list(res.values())[0]
    if df is None:
        return []
    rows = []
    try:
        idx = list(df.index)
        for field in fields:
            if field not in df.columns:
                return []
        for i in range(len(idx)):
            r = {"_dt": idx[i]}
            for field in fields:
                r[field] = fnum(df[field].iloc[i])
            rows.append(r)
    except Exception as e:
        if not quiet:
            log.error("解析 get_history 结果失败：%s" % e)
        return []
    return rows


def _index_like_code(code):
    if code in ("000001.SS", "399001.SZ"):
        return True
    if code in INDEX_FALLBACK or code in [v[0] for v in INDEX_FALLBACK.values()]:
        return True
    p = STATE.get("params") or {}
    return code in (p.get("index") or {})


def _param_prev_close(code):
    """参数包昨收：个股 prev_close / ETF close / 指数 closes[-1]。"""
    p = STATE.get("params") or {}
    st = (p.get("stocks") or {}).get(code) or {}
    v = fnum(st.get("prev_close"))
    if v:
        return v
    et = (p.get("etf") or {}).get(code) or {}
    v = fnum(et.get("close"))
    if v:
        return v
    idx = (p.get("index") or {}).get(code) or {}
    closes = [fnum(x) for x in (idx.get("closes") or []) if fnum(x)]
    return closes[-1] if closes else None


def _hist_today_ohlc(code, fq=None, quiet=False):
    """当日截止当前的 OHLC：30 分钟聚合，失败退 1 分钟，再退日线。只认今天。"""
    d0 = today_str()
    fields = ("open", "high", "low", "close")
    for freq in ("30m", "1m"):
        rows = hist_rows(code, 16, freq, fields, fq=fq, quiet=quiet)
        if not rows and fq:
            rows = hist_rows(code, 16, freq, fields, quiet=quiet)
        if not rows:
            continue
        todays = [r for r in rows if _row_day(r) == d0 and fnum(r.get("close")) > 0]
        if not todays or not any(r["low"] > 0 for r in todays):
            continue
        o = todays[0]["open"]
        h = max(r["high"] for r in todays)
        l = min(r["low"] for r in todays if r["low"] > 0)
        c = todays[-1]["close"]
        if o and c:
            return {"open_px": o, "high_px": h, "low_px": l, "last_px": c}
    rows = hist_rows(code, 2, "1d", fields, fq=fq, quiet=quiet)
    if not rows and fq:
        rows = hist_rows(code, 2, "1d", fields, quiet=quiet)
    if rows and _row_day(rows[-1]) == d0:
        r = rows[-1]
        if r.get("open") and r.get("close"):
            return {"open_px": r["open"], "high_px": r["high"],
                    "low_px": r["low"], "last_px": r["close"]}
    return None


def _bt_snap_cache_bucket():
    hm = str(STATE.get("slot_hm") or STATE.get("watch_hm") or "")
    if not hm:
        return None
    key = today_str() + "|" + hm
    cache = STATE.get("_bt_snap_cache")
    if not isinstance(cache, dict) or cache.get("key") != key:
        cache = {"key": key, "data": {}}
        STATE["_bt_snap_cache"] = cache
    return cache["data"]


def _hist_snap_for_code(code):
    """回测缺快照时，用 get_history 拼成快照字段。"""
    fq = None if _index_like_code(code) else HIST_FQ
    ohlc = _hist_today_ohlc(code, fq=fq, quiet=True)
    if not ohlc:
        return None
    snap = dict(ohlc)
    prev = _param_prev_close(code)
    if prev:
        snap["preclose_px"] = prev
    return snap


def _backtest_fill_history_snaps(out, codes):
    """快照缺失的代码用当日历史 K 线补齐。有快照的代码不动。"""
    missing = [c for c in codes if c not in out]
    if not missing:
        return out
    cache = _bt_snap_cache_bucket()
    filled = 0
    for code in missing:
        snap = cache.get(code) if cache is not None else None
        if snap is None:
            snap = _hist_snap_for_code(code)
            if cache is not None and snap:
                cache[code] = snap
        if snap:
            out[code] = snap
            filled += 1
    if filled and STATE.get("_bt_hist_fill_logged") != today_str():
        STATE["_bt_hist_fill_logged"] = today_str()
        log.info("[回测行情] 快照缺失，已用 get_history 补当日 OHLC %d/%d"
                 % (filled, len(missing)))
    return out


def idx_live_bar(code, prev_close, snaps=None):
    """指数当日 K 线：优先实时快照（与规则C同源）。

    实盘快照不可用时不退回 get_history / 分钟线。回测仍可拼当日 OHLC。
    """
    if snaps is None:
        snaps = get_snaps([code])
    s = snaps.get(code)
    if s:
        ts = s.get("hsTimeStamp")
        try:
            ts = "%d" % int(float(ts)) if ts else ""
        except Exception:
            ts = ""
        if not (len(ts) >= 14 and ts[:8] != today_str()):
            b = bar_from_snap(s, prev_close, abs_body=True)
            if b:
                return b
    if _is_live():
        return None
    return idx_intraday_bar(code, prev_close)


def idx_intraday_bar(code, prev_close):
    """指数当日「截止当前」的 K 线：用 30 分钟线聚合，失败退回日线。只认今天的 K 线。"""
    if not prev_close:
        return None
    ohlc = _hist_today_ohlc(code)
    if not ohlc:
        return None
    snap = dict(ohlc)
    snap["preclose_px"] = prev_close
    return bar_from_snap(snap, prev_close, abs_body=True)


# ═══════════════════════════════════════════════════════════════════════════
# 板块 / ETF / 指数
# ═══════════════════════════════════════════════════════════════════════════

def sector_bar(sec, snaps, prev_closes):
    """成分股等权 K 线：ret/body/upper/lower 均为相对昨收的百分数。"""
    rets, bodies, uppers, lowers = [], [], [], []
    for code in sec["codes"]:
        b = bar_from_snap(snaps.get(code), prev_closes.get(code))
        if not b:
            continue
        rets.append(b["ret"])
        bodies.append(b["body"])
        uppers.append(b["upper"])
        lowers.append(b["lower"])
    if len(rets) < 3:
        return None
    n = len(rets)
    body = sum(bodies) / n
    upper = sum(uppers) / n
    lower = sum(lowers) / n
    uob = (upper / body) if body > 1e-9 else (999.0 if upper > 0 else 0.0)
    return {
        "n": n, "ret": sum(rets) / n, "body": body, "upper": upper,
        "lower": lower, "uob": uob, "yang": body > 0,
        "mass": body * max(0.0, 1 - uob) if body > 0 else 0.0,
    }


def sector_fund(sec, snaps, params):
    """板块成分股「当日」主力净额合计（亿元）。

    全部成分股当日 fund 缺失 → 返回 (None, "none")，硬门槛记「当日资金流不可用」；
    绝不用参数包昨日合计顶替。成分股取数失败或超时超过 L2_SECTOR_MAX_MISS → 整板不可用；
    未超过或成分股没有大单成交时只合计有效票。
    返回 source：任一成分来自 l2 → "l2"；否则 snapshot / none。
    """
    total, any_ok, src_used = 0.0, False, "none"
    day = today_str()
    codes = sec["codes"]
    missed = []
    sk = day + "|sec|" + str(sec.get("name"))
    live = _is_live()
    for code in codes:
        v, s = get_fund(code, snaps, params)
        if v is None:
            why = (STATE.get("l2_broken") or {}).get(day + "|" + code)
            # 实盘：成分股 fund 缺失一律计入，不因尚未写入 l2_broken 就跳过
            if live or why:
                missed.append(code)
                if live or len(missed) > len(codes) * L2_SECTOR_MAX_MISS + 1e-9:
                    if sk not in STATE["l2_broken"]:
                        STATE["l2_broken"][sk] = "sector"
                        log.info("[资金流] %s 至少 %d/%d 只成分股逐笔取数失败或超时（%s），"
                                 "该板块资金流记为不可用"
                                 % (sec.get("name") or "?", len(missed), len(codes),
                                    "、".join(missed[:5])))
                    return None, "none"
            continue
        total += v
        any_ok = True
        if s == "l2":
            src_used = "l2"
        elif src_used != "l2" and s == "snapshot":
            src_used = "snapshot"
    if not any_ok:
        return None, "none"
    if missed and sk not in STATE["l2_broken"]:
        STATE["l2_broken"][sk] = "sector"
        log.info("[资金流] %s 有 %d/%d 只成分股逐笔取数失败或超时（%s），用其余成分股合计"
                 % (sec.get("name") or "?", len(missed), len(codes), "、".join(missed)))
    return total, src_used


def etf_bar(code, snaps, params):
    """ETF 当日 K 线 + 盘中均线（均线用参数包昨收序列 + 今日现价重算）。"""
    p = (params.get("etf") or {}).get(code)
    s = snaps.get(code)
    if not p or not s:
        return None
    b = bar_from_snap(s, p.get("close"))
    if not b:
        return None
    c = b["c"]
    tail = [fnum(x) for x in (p.get("closes") or []) if fnum(x)]
    for k, key in ((5, "ma5"), (10, "ma10"), (20, "ma20")):
        if len(tail) >= k - 1:
            b[key] = (sum(tail[-(k - 1):]) + c) / k
        elif p.get(key):
            b[key] = p[key]
    b["name"] = p.get("name") or ""
    b["pct"] = b["ret"]
    if b.get("ma20"):
        b["m20ext"] = (c / b["ma20"] - 1) * 100
    return b


def board_m20ext(sec, sb):
    """板块等权距自身 MA20（%）。

    参数包 eq_closes = 至 asof 的等权收盘指数（起点 100，对齐日记 board_close_series）；
    今日水平 = 昨水平 × (1 + 今日等权涨幅%)；MA20 用近 19 日历史 + 今日重算。
    序列不足 / 无今日板 K → 返回 None（定稿：均线算不出则不强行判过热）。
    """
    if not sec or not sb:
        return None
    tail = [fnum(x) for x in (sec.get("eq_closes") or []) if fnum(x)]
    if len(tail) < 19:
        return None
    last = tail[-1]
    if last <= 0:
        return None
    today = last * (1.0 + sb["ret"] / 100.0)
    ma20 = (sum(tail[-19:]) + today) / 20.0
    if ma20 <= 0:
        return None
    return (today / ma20 - 1.0) * 100.0


INDEX_FALLBACK = {"000001.SS": ("000300.SS", "沪深300"),
                  "399001.SZ": ("399106.SZ", "深证综指")}


def index_fallback_bar(code):
    """单个指数快照缺失时取替代指数的当日 K 线 → (bar, 替代代码, 名称)。

    实盘不拿沪深300/深证综指代替上证/深证。
    """
    alt, name = INDEX_FALLBACK[code]
    if _is_live():
        return None, alt, name
    snaps = get_snaps([alt])
    bar = today_index_bar(snaps.get(alt), _param_prev_close(alt))
    if not bar:
        bar = idx_live_bar(alt, _param_prev_close(alt), snaps)
    return bar, alt, name


def today_index_bar(s, prev=None):
    """今天的指数快照 → K 线；快照缺失或不是今天返回 None。

    回测快照缺失时 get_snaps 已把 get_history OHLC 填进同一字段，这里仍按快照口径解析。
    """
    if not s or not snap_is_today(s):
        return None
    return bar_from_snap(s, prev, abs_body=True)


def market_rules(sh_bar, sz_bar, sz_closes=None):
    """规则C（长上影禁开 / 豁免，逐侧判定）与规则B（深证跌势）。

    规则C 严格对齐 _brief_history.py::rule_c：
      对每一个 uob>=0.55 的一侧单独判断，该侧自己的
      「下影 > |实体|+上影」且「另一侧 阳线且涨幅≥+2%」→ 该侧豁免；
      否则记 ban。只要还有 ban → 本档禁开（不能用任一侧豁免放行）；每档按当时的指数 K 线重新判。
    """
    out = {"c_status": "none", "c_text": "", "b_down": False, "b_text": ""}

    def over(b):
        return b and b["uob"] >= UOB_MAX

    def fmt_uob(b):
        u = b["uob"]
        return "∞" if u >= 100 else ("%.2f" % u)

    # 逐侧判定：只判「自己超标」的一侧；未超标的一侧不参与，也不能替别人豁免
    ban, waive = [], []
    for name, idxb, oname, other in (
            ("上证", sh_bar, "深证", sz_bar),
            ("深证", sz_bar, "上证", sh_bar)):
        if not over(idxb):
            continue
        detail = "%s上影÷实体%s" % (name, fmt_uob(idxb))
        # 真源 shadow() 的 body 是 |实体|，这里同样取绝对值
        shape_ok = idxb["lower"] > abs(idxb["body"]) + idxb["upper"]
        other_ok = bool(other and other["yang"]
                        and other["ret"] >= MKT_WAIVE_OTHER_RET_MIN)
        if shape_ok and other_ok:
            waive.append("%s且%s阳线%+.2f%%≥%.0f%%"
                         % (detail, oname, other["ret"], MKT_WAIVE_OTHER_RET_MIN))
        else:
            ban.append(detail)
    if ban:
        out["c_status"] = "ban"
        out["c_text"] = ("长上影禁开：" + "、".join(ban)
                         + "（逐侧判定，门槛 %.2f；任一侧未豁免即本档禁开）" % UOB_MAX)
    elif waive:
        out["c_status"] = "waive"
        out["c_text"] = "长上影但全部超标侧豁免成立：" + "、".join(waive)

    if sz_bar:
        p = STATE.get("params") or {}
        idxp = (p.get("index") or {}).get("399001.SZ") or {}
        src = (idxp.get("closes") or []) if sz_closes is None else sz_closes
        closes = [fnum(x) for x in src if fnum(x)]
        c = sz_bar["c"]
        if len(closes) >= 10 and not sz_bar["yang"]:
            # 阴线/平盘：MA5<MA10 且现价在 MA5 下方，同样算跌势
            m5 = (sum(closes[-4:]) + c) / 5
            m10 = (sum(closes[-9:]) + c) / 10
            if m5 < m10 and c < m5:
                out["b_down"] = True
                out["b_text"] = ("深证跌势B成立（非阳线，MA5 %.3f<MA10 %.3f，现价%.3f在MA5下）"
                                 % (m5, m10, c))
            else:
                out["b_text"] = "深证跌势B不成立（非阳线，MA5 %.3f / MA10 %.3f / 现价%.3f）" % (
                    m5, m10, c)
        elif len(closes) >= 10:
            m5 = (sum(closes[-4:]) + c) / 5
            m10 = (sum(closes[-9:]) + c) / 10
            o = sz_bar["o"]
            frac = ((m5 - o) / (c - o)) if abs(c - o) > 1e-9 else 0.0
            # frac≥1 表示整根阳线实体都在 MA5 下方；展示封顶 100%，避免「实体3842%」
            frac_pct = min(max(frac, 0.0), 1.0) * 100.0
            if m5 < m10 and frac >= 2.0 / 3.0:
                out["b_down"] = True
                out["b_text"] = ("深证跌势B成立（阳线但MA5 %.3f<MA10 %.3f，实体%.0f%%压在MA5下）"
                                 % (m5, m10, frac_pct))
            else:
                out["b_text"] = "深证跌势B不成立（MA5 %.3f / MA10 %.3f / 压制%.0f%%）" % (
                    m5, m10, frac_pct)
        else:
            out["b_text"] = "指数收盘序列不足，B 规则跳过"
    else:
        out["b_text"] = "深证快照缺失，B 规则跳过"
    return out


# ═══════════════════════════════════════════════════════════════════════════
# 早判（10:30 / 11:30 / 14:00）
# ═══════════════════════════════════════════════════════════════════════════

def gate_pass(hm, s):
    if not s or not s["yang"]:
        return False
    if hm == "10:30":
        return s["ret"] >= 0.5 and s["uob"] < 0.85
    if hm == "11:30":
        return s["ret"] >= 0.6 and s["uob"] < 0.8
    if hm == "14:00":
        if s["ret"] < 0.5:
            return False
        if not (s["ret"] >= 0.8 or s["body"] >= 1.0):
            return False
        return s["uob"] < 0.65
    return False


def early_judge(hm):
    p = STATE["params"]
    idx = p.get("index") or {}
    szp = idx.get("399001.SZ") or {}
    shp = idx.get("000001.SS") or {}
    sz_prev = (szp.get("closes") or [None])[-1]
    sh_prev = (shp.get("closes") or [None])[-1]

    idx_snaps = get_snaps(["399001.SZ", "000001.SS"])
    sz = idx_live_bar("399001.SZ", sz_prev, idx_snaps)
    sh = idx_live_bar("000001.SS", sh_prev, idx_snaps)
    if not sz and not _is_live():
        alt_bar, alt, alt_name = index_fallback_bar("399001.SZ")
        if alt_bar:
            log.info("[早判 %s] 深证行情缺失，改用%s（%s）代替" % (hm, alt_name, alt))
            sz = alt_bar
    if not sz:
        log.error("[早判 %s] 取深证盘中失败，本次跳过" % hm)
        return None

    g_ok = gate_pass(hm, sz)
    STATE["early_gate_raw"] = (today_str(), hm, bool(g_ok))
    bounce_th = GATE_CFG[hm]["bounce"]

    # 昨大阳：上证 + 深证都看，口径对齐 _intraday_early_yang.py::is_idx_big / build_context
    # （阳线 / uob<0.55 / 涨幅≥1% 或 |实体|≥1.5%），不再只看深证 pcts[-1]>=1.0
    last_d = p.get("last_data_date")
    d1_info = {
        "深证": idx_big_days(szp, last_d),
        "上证": idx_big_days(shp, last_d),
    }
    d1_big = any(v["yday_big"] for v in d1_info.values())
    d1_who = ["%s%+.2f%%" % (lab, v["yday_ret"])
              for lab, v in d1_info.items()
              if v["yday_big"] and v["yday_ret"] is not None]
    strong = bool(g_ok and (not d1_big) and sz["bounce"] >= bounce_th
                  and sz["above_open"] >= ABOVE_OPEN)

    log.info("=" * 64)
    log.info("[早判 %s] 深证 涨幅%.2f%% 实体%.2f%% 上影÷实体%.2f 低点拉升%.2f%% 高于开盘%.2f%%"
             % (hm, sz["ret"], sz["body"], sz["uob"], sz["bounce"], sz["above_open"]))
    log.info("[早判 %s] 过闸=%s 昨大阳=%s%s 较强=%s（门槛：拉升≥%.1f%% 且 高于开盘≥%.1f%%）"
             % (hm, "是" if g_ok else "否", "是" if d1_big else "否",
                ("（" + "/".join(d1_who) + "）") if d1_who else "",
                "是★" if strong else "否", bounce_th, ABOVE_OPEN))
    log.info("[早判 %s] 昨大阳口径 is_idx_big：上证+深证 / 阳线 / uob<%.2f / "
             "涨幅≥%.1f%% 或 |实体|≥%.1f%%（数据源 %s）"
             % (hm, UOB_MAX, YANG_RET_MIN, YANG_BODY_MIN,
                "/".join(sorted(set(v["src"] for v in d1_info.values())))))
    if sh:
        log.info("[早判 %s] 上证 涨幅%.2f%% 上影÷实体%.2f"
                 % (hm, sh["ret"], sh["uob"]))

    # W 预警（观察级），对齐 _intraday_early_yang.py：
    # 昨日非指数大阳、此前最近一次指数大阳距昨日 ≥3 个交易日、且有未跌穿的潜力一级板块
    gap = idx_big_gap((szp, shp), last_d)
    if "w_themes" in p:
        themes = [t[0] for t in (p.get("w_themes") or []) if t]
    else:
        # 旧参数包没有 w_themes：用各板块 eq5 近似
        themes = []
        for sec in p.get("sectors") or []:
            eq5 = [x for x in (sec.get("eq5") or []) if x is not None]
            if eq5 and max(eq5) >= BOARD_RET_MIN and sum(eq5) > -2.0:
                key = str(sec["name"]).split("-")[0]
                if key not in themes:
                    themes.append(key)
    if d1_big:
        log.info("[早判 %s] W预警：昨日大盘已出大阳，不作预警" % hm)
    elif gap < 3:
        log.info("[早判 %s] W预警：指数大阳空窗 %d 日（需 ≥3），不作预警" % (hm, gap))
    elif themes:
        log.info("[早判 %s] W预警：有，潜力板块 %s（共 %d 个）"
                 % (hm, "、".join(themes[:4]), len(themes)))
    else:
        log.info("[早判 %s] W预警：无（没有未跌穿的潜力一级板块）" % hm)

    if strong and hm == BUY_TIME:
        log.info("[早判 %s] ★ 四项全过（本时点随后正式速判开仓，不再重复联动）" % hm)
    elif strong:
        log.info("[早判 %s] ★ 四项全过 → 立即联动跑一次速判（仅记录，不下单）" % hm)
        try:
            r = brief_judge()
            log.info("[早判 %s] 联动速判结论：%s｜%s"
                     % (hm, r["decision"], r["text"]))
        except Exception as e:
            log.error("[早判 %s] 联动速判失败：%s（不影响早判结论）" % (hm, e))
    log.info("=" * 64)
    return {"gate": bool(g_ok), "strong": bool(strong)}


# ═══════════════════════════════════════════════════════════════════════════
# 速判（14:45）
# ═══════════════════════════════════════════════════════════════════════════

def brief_judge():
    p = STATE["params"]
    sectors = p.get("sectors") or []
    prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}

    # 一次性取全部个股 + ETF + 指数快照
    all_codes = []
    for sec in sectors:
        all_codes.extend(sec["codes"])
        if sec.get("etf"):
            all_codes.append(sec["etf"])
    all_codes.extend(["399001.SZ", "000001.SS"])
    all_codes = list(dict.fromkeys(all_codes))
    snaps = get_snaps(all_codes)
    log.info("[速判] 快照 %d/%d 只" % (len(snaps), len(all_codes)))

    if not STATE["snap_logged"] and snaps:
        k = list(snaps)[0]
        log.info("[速判] 快照字段示例（%s）：%s" % (k, sorted(snaps[k].keys())))
        STATE["snap_logged"] = True

    # 指数
    idx_p = p.get("index") or {}
    sz_prev = ((idx_p.get("399001.SZ") or {}).get("closes") or [None])[-1]
    sh_prev = ((idx_p.get("000001.SS") or {}).get("closes") or [None])[-1]
    sz = idx_live_bar("399001.SZ", sz_prev, snaps) or today_index_bar(snaps.get("399001.SZ"), sz_prev)
    sh = idx_live_bar("000001.SS", sh_prev, snaps) or today_index_bar(snaps.get("000001.SS"), sh_prev)
    def uob_txt(b):
        if not b:
            return "缺失"
        return "∞" if b["uob"] >= 100 else ("%.2f" % b["uob"])

    if not sz or not sh:
        again = get_snaps(["399001.SZ", "000001.SS"])
        sz = sz or idx_live_bar("399001.SZ", sz_prev, again) or today_index_bar(again.get("399001.SZ"), sz_prev)
        sh = sh or idx_live_bar("000001.SS", sh_prev, again) or today_index_bar(again.get("000001.SS"), sh_prev)
    sz_closes = None
    if bool(sz) != bool(sh):
        code, label = ("000001.SS", "上证") if not sh else ("399001.SZ", "深证")
        if _is_live():
            log.error("[速判] %s快照缺失，实盘不用替代指数" % label)
        else:
            alt_bar, alt, alt_name = index_fallback_bar(code)
            if alt_bar:
                log.info("[速判] %s快照缺失，改用%s（%s）代替" % (label, alt_name, alt))
                if code == "000001.SS":
                    sh = alt_bar
                else:
                    sz = alt_bar
                    sz_closes = [r[4] for r in hist_bars_done(alt, HIST_DAYS)]
            else:
                log.error("[速判] %s快照缺失，替代指数%s也取不到" % (label, alt_name))
    rules = market_rules(sh, sz, sz_closes)
    if not sz or not sh:
        miss = "、".join(n for n, b in (("上证", sh), ("深证", sz)) if not b)
        miss_why = ("%s快照缺失，无法判定规则C" % miss) if _is_live() else (
            "%s快照与历史K线均缺失，无法判定规则C" % miss)
        return log_decision("不开", "指数行情缺失 → 今天不新开仓",
                            [miss_why], None, rules, None)
    log.info("[速判] 规则C：%s" % (rules["c_text"] or "未触发（上证%s/深证%s）"
                                   % (uob_txt(sh), uob_txt(sz))))
    log.info("[速判] %s" % rules["b_text"])

    # 大涨池
    pool = []
    for sec in sectors:
        sb = sector_bar(sec, snaps, prev_closes)
        if sb and sb["ret"] >= BOARD_RET_MIN:
            item = dict(sb)
            item["name"] = sec["name"]
            item["etf"] = sec.get("etf")
            pool.append(item)
    pool.sort(key=lambda x: -x["mass"])
    log.info("[速判] 大涨池 %d 个：%s" % (len(pool), "、".join(
        "%s %+.2f%%" % (x["name"], x["ret"]) for x in pool[:6]) or "—"))

    if rules["c_status"] == "ban":
        return log_decision("不开", "规则C倾向 → 本档不新开仓", [], None, rules, None)
    if not pool:
        return log_decision("不开", "无合格大涨板块 → 不开", ["大涨池为空"], None, rules, None)

    # 逐个候选核硬门槛（按阳柱质量从高到低，核完整个大涨池，不再人为截断前 6）
    fails_all = []
    etf_limited = []      # 已判「开ETF」但 ETF 涨停买不进的板块；非空后只找下一只可开的 ETF
    for cand in pool:
        sb = cand
        sec_obj = next(s for s in sectors if s["name"] == cand["name"])
        etf = etf_bar(cand["etf"], snaps, p) if cand.get("etf") else None
        # 先用占位 fund 核其余门槛：已不过就不拉整板 L2 逐笔（大涨日池子大，防 14:45 超时）
        pre_fails, _pre = hard_gate(sb, etf, 1.0)
        if pre_fails:
            fund, fsrc = None, "未取（其余门槛已不过）"
            fails, detail = pre_fails, _pre
        else:
            fund, fsrc = sector_fund_buy(sec_obj, snaps, p)
            fails, detail = hard_gate(sb, etf, fund)
        fund_txt = ("%+.2f亿" % fund) if fund is not None else "当日不可用"
        log.info("[速判] 候选 %s：实体%+.2f%% 上影÷实体%.2f fund%s(%s) ETF%s → %s"
                 % (cand["name"], sb["body"], sb["uob"], fund_txt, fsrc,
                    ("涨幅%+.2f%% 上影÷实体%.2f 量级比%.2f"
                     % (etf["pct"], etf["uob"], detail.get("量级比", 0))) if etf else "缺失",
                    "过" if not fails else "未过（" + "；".join(fails) + "）"))
        if fails:
            fails_all.append((cand["name"], fails))
            continue

        # 硬门槛通过 → 看要不要改打股
        why = []
        if rules["b_down"]:
            why.append("深证跌势B")
        if etf and etf["yang"]:
            o, c = etf["o"], etf["c"]
            if etf.get("ma5") and abs(c - o) > 1e-9:
                frac = (etf["ma5"] - o) / (c - o)
                if frac >= 2.0 / 3.0:
                    why.append("ETF自身弱阳（%.0f%%压在MA5下）"
                               % (min(max(frac, 0.0), 1.0) * 100.0))
        # 过热 A：板或 ETF 距自身 MA20 > +10%（定稿第 52 行；算不出的一侧跳过）
        hot_bits = []
        b_ext = board_m20ext(sec_obj, sb)
        if b_ext is not None and b_ext > EXT20_MAX:
            hot_bits.append("板距MA20%+.1f%%" % b_ext)
        if etf and etf.get("m20ext") is not None and etf["m20ext"] > EXT20_MAX:
            hot_bits.append("ETF距MA20%+.1f%%" % etf["m20ext"])
        if hot_bits:
            why.append("过热A（" + "、".join(hot_bits) + "）")

        if why:
            if etf_limited:
                # 首选 ETF 涨停后只顺延找可开的 ETF，不改去打股
                log.info("[速判] 顺延跳过 %s：%s（只找可开ETF）" % (cand["name"], " + ".join(why)))
                continue
            pick_stock = pick_candidate_stock(cand, sectors, snaps, p, prev_closes)
            if pick_stock is None:
                # 定稿：无合格代表股 → 不退回 ETF，当日不追；target=None 保证不下单
                return log_decision("不开", "改打股倾向但无合格代表股 → 当日不追",
                                    why + ["无合格代表股（无人上穿 / 当日资金流不可用）"],
                                    cand, rules, None)
            return log_decision("打股", "改打股短差倾向（" + " + ".join(why) + "）",
                                why, cand, rules, pick_stock)
        if etf and is_limit_up(etf.get("pc"), etf["c"], etf["h"], cand["etf"], "",
                               etf.get("up_px")):
            etf_limited.append("%s(%s %+.2f%%)" % (cand["name"], cand["etf"], etf["pct"]))
            log.info("[速判] %s 对应ETF %s 已涨停（%+.2f%%）买不进 → 顺延找下一个可开ETF的板块"
                     % (cand["name"], cand["etf"], etf["pct"]))
            continue
        why_ok = ["硬门槛过", "C未禁"]
        if etf_limited:
            why_ok.append("顺延：前序ETF涨停 " + "、".join(etf_limited))
        return log_decision("开ETF", "可开对应ETF（硬门槛四项全过 + 未触发A/B/弱阳）",
                            why_ok, cand, rules,
                            {"code": cand["etf"], "reason": cand["name"] + " 对应ETF"})

    if etf_limited:
        return log_decision("不开", "可开ETF全部涨停 → 今天不开",
                            ["ETF涨停买不进：" + "、".join(etf_limited),
                             "其余大涨板块无可开ETF"], None, rules, None)
    return log_decision("不开", "硬门槛未过 → 今天不开",
                        ["硬门槛未过"] + [f[0] + "：" + f[1][0] for f in fails_all[:3]],
                        None, rules, None)


def hard_gate(sb, etf, fund):
    fails = []
    detail = {}
    detail["板实体"] = round(sb["body"], 2)
    detail["板上影÷实体"] = round(sb["uob"], 2)
    detail["板涨幅"] = round(sb["ret"], 2)
    detail["fund"] = None if fund is None else round(fund, 2)
    if not sb["yang"] or sb["body"] < BOARD_BODY_MIN:
        fails.append("板块非大阳（实体%+.2f%%＜%.0f%%）" % (sb["body"], BOARD_BODY_MIN))
    if sb["uob"] >= UOB_MAX:
        fails.append("板块上影÷实体%.2f≥%.2f" % (sb["uob"], UOB_MAX))
    if fund is None:
        if _buy_path_l2_relax():
            _log_backtest_l2_pass("硬门槛板块fund")
            detail["fund"] = BACKTEST_L2_PASS_FUND
            fund = BACKTEST_L2_PASS_FUND
        else:
            # 当日资金流不可用 → 判失败，绝不拿昨日 fund 顶替（P1-4）
            fails.append("当日资金流不可用（L2主力缺失，不用昨日 fund 顶替）")
    if fund is not None and fund <= 0:
        fails.append("主力净流入fund=%+.2f≤0" % fund)

    if not etf:
        fails.append("缺对应ETF数据")
        return fails, detail
    detail["ETF涨幅"] = round(etf["pct"], 2)
    detail["ETF上影÷实体"] = round(etf["uob"], 2)
    if not etf["yang"]:
        fails.append("ETF非阳（板与ETF须同阳）")
    if etf["uob"] >= UOB_MAX:
        fails.append("ETF上影÷实体%.2f≥%.2f" % (etf["uob"], UOB_MAX))
    br = sb["ret"]
    ratio = (etf["pct"] / br) if abs(br) > 1e-9 else 0.0
    detail["量级比"] = round(ratio, 2)
    if ratio < SCALE_RATIO_MIN:
        fails.append("量级不匹配（板%+.1f%%/ETF%+.1f%%，比%.2f＜%.2f）"
                     % (br, etf["pct"], ratio, SCALE_RATIO_MIN))
    return fails, detail


def amt_ratio(code, snap=None):
    """当日主力净额比（%）= (大单买−大单卖) / (大单买+大单卖) × 100。

    优先 L2 聚合；L2/pending 失败返回 None（不拿快照冒充）。
    仅 l2_api_missing 时用快照金额字段兜底（离线自测）。
    """
    f = aggregate_l2_fund(code)
    if f is not None and f.get("ratio") is not None:
        return f["ratio"]
    if _is_live() or not STATE.get("l2_api_missing"):
        return None
    s = snap
    if not s:
        return None
    buy = num(pick(s, FUND_BUY_AMT_FIELDS))
    sell = num(pick(s, FUND_SELL_AMT_FIELDS))
    if buy is None or sell is None or (buy + sell) <= 0:
        return None
    return (buy - sell) / (buy + sell) * 100


def pick_candidate_stock(cand, sectors, snaps, p, prev_closes):
    """打股候选（对齐本地 _brief_history.py::pick_candidates）：
       ① 主力净额比上穿 0（昨 ≤0 < 今）② 当日主力净流入 > 0
       ③ 当日不跌且未涨停（按 is_limit_up 分板判定，不再 0~7% 一刀切）
       ④ 取 Δ 净额比最大者
       当日 fund / 净额比 / 昨净额比缺失的票直接跳过；
       无人上穿 → 返回 None（当日不追），不退回 ETF、也不取「净流入最大」。
    """
    sec = next((s for s in sectors if s["name"] == cand["name"]), None)
    if not sec:
        return None

    stocks = p.get("stocks") or {}
    etf_codes = set((p.get("etf") or {}).keys())
    crossed = []
    relaxed = []
    for code in sec["codes"]:
        # 打股只买上证/深证/创业板；禁 688/北交所（ETF 不走本函数）
        if not tradable_for_buy(code, etf_codes):
            continue
        s = snaps.get(code)
        b = bar_from_snap(s, prev_closes.get(code))
        if not b or b["ret"] < 0:
            continue
        nm = (stocks.get(code) or {}).get("name") or ""
        if is_limit_up(b["pc"], b["c"], b["h"], code, nm, b.get("up_px")):
            continue
        fund, src = get_fund(code, snaps, p)
        today_r = amt_ratio(code, s)
        prev_r = (stocks.get(code) or {}).get("amt_ratio_prev")
        relax = _buy_path_l2_relax()
        src_ok = (src == "l2") if _is_live() else (src in ("l2", "snapshot"))
        l2_ok = (src_ok and fund is not None and fund > 0
                 and today_r is not None and prev_r is not None
                 and prev_r <= 0 < today_r)
        if l2_ok:
            crossed.append({"code": code, "fund": fund, "ret": b["ret"],
                            "today_r": today_r, "prev_r": prev_r,
                            "delta": today_r - prev_r, "backtest_pick": False})
        elif relax:
            if fund is None or fund <= 0:
                fund = BACKTEST_L2_PASS_FUND
            _log_backtest_l2_pass("打股%s L2净额/净额比" % code)
            relaxed.append({"code": code, "fund": fund, "ret": b["ret"],
                            "today_r": today_r, "prev_r": prev_r,
                            "delta": b["ret"], "backtest_pick": True})
        else:
            continue

    pool = crossed if crossed else relaxed
    if not pool:
        return None
    pool.sort(key=lambda x: (-x["delta"], -x["ret"]))
    best = pool[0]
    if best.get("backtest_pick"):
        best["reason"] = (
            "板块 %s｜回测无L2：按当日不跌且未涨停选取（涨幅%+.2f%%；"
            "未核验净额比上穿与主力净流入）"
            % (cand["name"], best["ret"]))
    else:
        best["reason"] = ("板块 %s 内主力净额比上穿（昨%.1f%%→今%.1f%%，Δ%+.1f）、"
                          "净流入%+.2f亿、当日%+.2f%%"
                          % (cand["name"], best["prev_r"], best["today_r"],
                             best["delta"], best["fund"], best["ret"]))
    return best


def log_decision(decision, dtext, why, cand, rules, target):
    log.info("=" * 64)
    log.info("[速判结论] %s｜%s" % (decision, dtext))
    for w in why or []:
        log.info("  · %s" % w)
    if cand:
        log.info("  首选板块：%s 等权%+.2f%% 对应ETF %s"
                 % (cand["name"], cand["ret"], cand.get("etf") or "未映射"))
    if target:
        log.info("  标的：%s（%s）" % (target["code"], target.get("reason", "")))
    log.info("=" * 64)
    return {"decision": decision, "text": dtext, "why": why or [],
            "sector": cand["name"] if cand else None, "target": target,
            "ruleC": rules.get("c_status"), "ruleB": rules.get("b_down")}


# ═══════════════════════════════════════════════════════════════════════════
# 下单（默认关闭）
# ═══════════════════════════════════════════════════════════════════════════

def portfolio_total(pf):
    """账户总资产：PTrade 字段为 portfolio_value，兼容旧写法 total_value。"""
    if pf is None:
        return 0.0
    for k in ("portfolio_value", "total_value"):
        v = fnum(getattr(pf, k, 0))
        if v > 0:
            return v
    return 0.0


def clamp_limit_px(code, px, s):
    """把委托限价限制在快照的涨停价 up_px 与跌停价 down_px 之间。"""
    if not px or not isinstance(s, dict):
        return px
    pc = fnum(pick(s, ("preclose_px", "preclose", "prev_close", "yesterday_close")))
    up = fnum(pick(s, ("up_px", "high_limit")))
    dn = fnum(pick(s, ("down_px", "low_limit")))
    if pc > 0:
        if pc < up < pc * 2 and px > up:
            px = round_limit_px(code, up, side="sell")
        if 0 < dn < pc and px < dn:
            px = round_limit_px(code, dn, side="buy")
    return px


def try_buy(code, pct_of_total, reason, hm, context=None):
    if not code:
        log.info("[下单] 无标的，跳过")
        return
    p = STATE.get("params") or {}
    uni = buy_universe_block_reason(code, set((p.get("etf") or {}).keys()))
    if uni:
        log.info("[下单] 放弃：%s" % uni)
        return
    if not TRADE_ENABLE:
        log.info("[下单·模拟] 应买入 %s，金额=总资产×%.0f%%（%s）——TRADE_ENABLE=False 未真实下单"
                 % (code, pct_of_total * 100, reason))
        return

    now = datetime.datetime.now()
    hhmm = now.strftime("%H:%M")
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:])
        t0h, t0m = int(hm[:2]), int(hm[3:])
        if (h * 60 + m) - (t0h * 60 + t0m) > SIGNAL_WINDOW_MIN:
            log.info("[下单] 已超出 %s 后 %d 分钟窗口，放弃（防延迟补单）" % (hm, SIGNAL_WINDOW_MIN))
            return
    except Exception:
        pass

    if STATE.get("orders", 0) >= MAX_ORDERS_PER_DAY:
        log.info("[下单] 已达单日上限 %d 次，放弃" % MAX_ORDERS_PER_DAY)
        return

    s = get_snaps([code]).get(code)
    if not s:
        log.error("[下单] 取 %s 快照失败，放弃" % code)
        return
    last = num(pick(s, ("last_px", "last", "close", "price")))
    if not last or last <= 0:
        log.error("[下单] %s 价格异常（%s），放弃" % (code, last))
        return
    # 涨跌停保护：对齐本地 is_limit_up（ST 5% / 主板 10% / 创科 20% / 北交 30%），
    # 不再用 ret>9.5 一刀切（会漏掉未涨停的创/科票，也会误砍 ETF）
    b = bar_from_snap(s)
    if b:
        pm = STATE.get("params") or {}
        nm = ((pm.get("stocks") or {}).get(code) or {}).get("name") or ""
        if is_limit_up(b["pc"], b["c"], b["h"], code, nm, b.get("up_px")):
            log.info("[下单] %s 当日 %+.2f%% 已触及涨停，买不进，放弃" % (code, b["ret"]))
            return

    # 与 try_sell 相同：显式传 context，不依赖模块级全局（否则 NameError，实盘买不进去）
    pf = getattr(context, "portfolio", None) if context is not None else None
    if pf is None:
        pf = getattr(g, "portfolio", None)
    cash = fnum(getattr(pf, "cash", 0)) if pf is not None else 0.0
    total = portfolio_total(pf)
    if total <= 0:
        log.error("[下单] 读不到账户总资产（portfolio_value），放弃")
        return None
    value = min(total * pct_of_total, cash * 0.98)
    if value < 1000:
        log.info("[下单] 可用资金不足（%.0f 元），放弃" % value)
        return

    price = clamp_limit_px(code, round_limit_px(code, last * (1 + BUY_BUFFER), side="buy"), s)
    if not price:
        log.error("[下单] %s 限价异常（last=%s），放弃" % (code, last))
        return None
    bare = str(code).split(".")[0][-6:]
    min_qty = 200 if bare.startswith(("688", "689")) else 100
    if value < price * min_qty:
        log.info("[下单] %s 可用金额 %.0f 元不足最低买入 %d 股（约 %.0f 元），放弃"
                 % (code, value, min_qty, price * min_qty))
        return None
    try:
        oid = order_value(code, round(value, 2), limit_price=price)
        if not oid:
            log.error("[下单] %s 委托创建失败（order_value 未返回订单号），不登记台账" % code)
            return None
        STATE.setdefault("buy_oids", {})[code] = oid
        STATE["orders"] = STATE.get("orders", 0) + 1
        try:
            g.orders = STATE["orders"]
        except Exception:
            pass
        save_intraday_state()
        log.info("[下单] 买入 %s 约 %.0f 元 限价 %s（%s）" % (code, value, price, reason))
        log.info("[下单] 委托已提交，收盘后请核对成交")
        return price                    # 供卖出栈登记开仓价（委托限价近似）
    except Exception as e:
        log.error("[下单] %s 下单失败：%s" % (code, e))
        return None


# ═══════════════════════════════════════════════════════════════════════════
# 卖出栈 v2
# 主真源：改：我现在计划重新制定一下我的策略：.txt 第 33-57 行
#   （33-49 常规仓买ETF与五条卖出；51-57 规则A 过热改打股与次日回落1%）
# 对照实现：策略研究/脚本/_gen_daily_diary_v6.py 第 871-985 行
#   （ew_board_bar / check_yin_pair / is_buy_signal_row / 卖出优先级 /
#    pullback_exit_px）与 _backtest_diary_v6_wr.py 第 100-215 行
#   （胜率回测的同一套清仓判定；通过 exec 复用 diary 前半段，非独立口径）
# 判定写成纯函数 eval_*_exit（不取行情、不下单），便于离线构造用例逐条验收。
# ═══════════════════════════════════════════════════════════════════════════

def classify_shape(o, h, l, c, pc):
    """移植 .多板块分析.ref/candle_shape.py::classify，逐字对齐形态标签。"""
    if o is None or h is None or l is None or c is None or pc is None or pc == 0:
        return None
    rng, body = h - l, c - o
    ab, upper, lower = abs(body), h - max(o, c), min(o, c) - l
    if rng <= 1e-9:
        return "阳柱" if body > 0 else ("阴柱" if body < 0 else "十字星")
    if ab / rng < 0.30:
        return "+十字星" if c >= pc else "-十字星"
    if upper / rng >= 0.45 and upper >= 2 * max(lower, ab) and ab / rng < 0.5:
        return "上影线"
    if lower / rng >= 0.45 and lower >= 2 * max(upper, ab) and ab / rng < 0.5:
        return "下影线"
    pct = ab / pc * 100
    if body > 0:
        return ("小阳柱" if pct < 1.6 else "阳柱" if pct < 3.2
                else "中阳柱" if pct < 4.5 else "大阳柱")
    return ("小阴柱" if pct < 1.6 else "阴柱" if pct < 3.2
            else "中阴柱" if pct < 4.5 else "大阴柱")


def sector_ohlc(sb):
    """sector_bar 的百分数指标 → 等权 OHLC（pc=100），供形态分类。

    保留为「无快照时的近似口径」/ 纯函数构造用例；实盘 check_exits 一律优先用
    sector_ohlc_ew()（严格按真源 ew_board_bar 先平均 OHLC 再算形态）。
    """
    if not sb:
        return None
    c = 100.0 + sb["ret"]
    o = c - sb["body"]
    return (o, max(o, c) + sb["upper"], min(o, c) - sb["lower"], c, 100.0)


def sector_ohlc_ew(sec, snaps, prev_closes):
    """严格对齐 _gen_daily_diary_v6.py::ew_board_bar（第 221-261 行）的等权 K 线。

    真源口径：每只成分股先按各自昨收归一到 100，再对 o/h/l/c 分别等权平均，
    然后由「平均 OHLC」算形态 / 上影 / 下影 / 实体。
    不能用「平均上影、平均下影反推 h/l」：avg(max(o_i,c_i)) ≥ max(avg(o),avg(c))、
    avg(min(o_i,c_i)) ≤ min(avg(o),avg(c))，反推会人为放大振幅，把「下影线 /
    十字星」误判成「阴柱」，导致 ① 阴柱双杀误触发。
    返回 (o, h, l, c, 100.0)；有效成分股 < 2 只 → None（与真源一致）。
    """
    o_, h_, l_, c_ = [], [], [], []
    for code in (sec or {}).get("codes") or []:
        b = bar_from_snap(snaps.get(code), (prev_closes or {}).get(code))
        if not b or not b.get("pc") or b["pc"] <= 0:
            continue
        if any(b.get(k) is None for k in ("o", "h", "l", "c")):
            continue          # 真源：OHLC 任一缺失就不纳入等权
        k = 100.0 / b["pc"]
        o_.append(b["o"] * k)
        h_.append(b["h"] * k)
        l_.append(b["l"] * k)
        c_.append(b["c"] * k)
    if len(c_) < 2:
        return None
    n = len(c_)
    return (sum(o_) / n, sum(h_) / n, sum(l_) / n, sum(c_) / n, 100.0)


def yang_ok(bar, ohlc, ret_min):
    """④ 合格大阳：对齐 diary_v6::yang_ok（第 432-440 行）。

    形态 ∈ YANG_SHAPES + 涨幅 ≥ ret_min + 上影÷实体 < UOB_MAX；
    与 yin_ok 对称。硬门槛仍复用 hard_gate，不另造一套。
    """
    if not bar or not ohlc:
        return False
    if classify_shape(*ohlc) not in YANG_SHAPES:
        return False
    if bar["ret"] < ret_min:
        return False
    o, h, l, c, pc = ohlc
    ab, upper = abs(c - o), h - max(o, c)
    return (upper / ab if ab > 1e-12 else 999.0) < UOB_MAX


def yin_ok(bar, ohlc, ret_min):
    """镜像大阴：形态 + 跌幅≥ret_min + 下影÷|实体|<0.55（对齐 yin_ok）。"""
    if not bar or not ohlc:
        return False
    o, h, l, c, pc = ohlc
    if classify_shape(o, h, l, c, pc) not in YIN_SHAPES:
        return False
    if bar["ret"] > -ret_min:
        return False
    ab, lower = abs(c - o), min(o, c) - l
    return (lower / ab if ab > 1e-12 else 999.0) < UOB_MAX


def check_yin_pair(sb, eb, board_ohlc=None):
    """① 板+ETF 同时镜像大阴且同量级 → (bool, 说明)。

    board_ohlc 由 check_exits 传入严格等权 OHLC；不传则退回 sector_ohlc(sb)
    近似口径（纯函数构造用例保持既有结论不漂移）。
    """
    if not sb or not eb:
        return False, "K线缺失"
    ob = board_ohlc or sector_ohlc(sb)
    oe = (eb["o"], eb["h"], eb["l"], eb["c"], eb["pc"])
    if not (yin_ok(sb, ob, BOARD_RET_MIN) and yin_ok(eb, oe, ETF_RET_MIN)):
        return False, "非板+ETF镜像大阴"
    if sb["ret"] < 0:
        ratio = eb["pct"] / sb["ret"]          # 两个负数相除为正
        if ratio < SCALE_RATIO_MIN:
            return False, "阴柱量级不匹配%.2f" % ratio
    return True, "板%+.2f%%/ETF%+.2f%%" % (sb["ret"], eb["pct"])


def in_buy_signal(sec, snaps, p, prev_closes, board_ohlc=None):
    """④ 当日该板块是否处于买入条件（合格大阳 + 硬门槛全过 + 当日 fund>0）。

    任务书 §④：「买入条件 = 硬门槛同口径：板+ETF 合格大阳 + fund>0，
    复用现有硬门槛函数，不要另造一套」→ 这里不重写门槛，只在 hard_gate
    之前补齐真源 is_buy_signal_row / check_pair 的「合格大阳」定义
    （形态 ∈ YANG_SHAPES + 涨幅门槛 + 上影÷实体），避免小阳/十字星被误算成
    第 2 次进入信号。

    返回 True/False；K 线或当日 fund 不可用 → None（未知）。
    None 时 eval_etf_exit 不改 in_buy_signal / buy_entries，避免「缺数据」
    被当成「离开信号」，次日误计第 2 次进入。
    """
    if not sec:
        return False
    sb = sector_bar(sec, snaps, prev_closes)
    eb = etf_bar(sec.get("etf"), snaps, p) if sec.get("etf") else None
    if not sb or not eb:
        return None
    bo = board_ohlc or sector_ohlc(sb)
    eo = (eb["o"], eb["h"], eb["l"], eb["c"], eb["pc"])
    # K 线已不符合时结论确定为 False，不依赖资金流
    if not (yang_ok(sb, bo, BOARD_RET_MIN) and yang_ok(eb, eo, ETF_RET_MIN)):
        return False
    fails, _detail = hard_gate(sb, eb, 1.0)
    if fails:
        return False
    fund, _src = sector_fund(sec, snaps, p)
    if fund is None:
        return None
    return fund > 0


def _sector_name_for_code(code, etf=None):
    """用代码/ETF 反查板块名。接回时台账若丢了板块，避免写成「未映射」。"""
    secs = (STATE.get("params") or {}).get("sectors") or []
    if not secs and STATE.get("board_map"):
        secs = (STATE.get("board_map") or {}).get("sectors") or []
    code = str(code or "")
    etf = str(etf or "")
    bare = code.split(".")[0][-6:]
    for sec in secs:
        name = sec.get("name")
        if not name:
            continue
        sec_etf = str(sec.get("etf") or "")
        if code and sec_etf and (code == sec_etf or code.split(".")[0] == sec_etf.split(".")[0]):
            return name
        if etf and sec_etf and (etf == sec_etf or etf.split(".")[0] == sec_etf.split(".")[0]):
            return name
        pool = list(sec.get("codes") or [])
        for m in (sec.get("members") or []):
            pool.append(m.get("code") if isinstance(m, dict) else m)
        for c in pool:
            cs = str(c or "")
            if not cs:
                continue
            if cs == code or cs.split(".")[0][-6:] == bare:
                return name
    return None


def find_sector(pos, sectors):
    """账本 name → etf 反查板块（任务书 §持仓账本）。

    从券商真实持仓重建的最小账本里 name 可能为空；若只按 name 查，
    ①阴柱双杀 / ④二次信号 / ⑤双下穿 会永久失效。
    """
    name = pos.get("name") or pos.get("sector")
    if name:
        hit = next((s for s in sectors if s.get("name") == name), None)
        if hit:
            return hit
    etf = pos.get("etf")
    if etf:
        return next((s for s in sectors if s.get("etf") == etf), None)
    return None


def held_trade_days(open_date, p):
    """开仓日=0、下一交易日=1。参数包盘后生成、天然滞后一天，故把今天补进序列。"""
    # 统一 YYYYMMDD，避免 trade_dates 带横线时对不上 ledger.open_date
    ds = [_day_key(d) for d in (p.get("trade_dates") or []) if _day_key(d)]
    t = today_str()
    if t not in ds and (not ds or t > ds[-1]):
        ds.append(t)
    od = _day_key(open_date)
    if od and od in ds:
        return len(ds) - 1 - ds.index(od)
    # 开仓日不在日历里（老仓 / 日历缺失）→ 按工作日数兜底，避免 ②④ 与打股兜底静默失效
    try:
        cur = datetime.datetime.strptime(od, "%Y%m%d")
        end = datetime.datetime.strptime(t, "%Y%m%d")
    except Exception:
        return None
    if cur > end:
        return None
    n = 0
    while cur < end:
        cur += datetime.timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def next_trade_day(d, p):
    """账本 exit_date：开仓日的下一交易日（打股预定次日必卖日）。

    优先查参数包 trade_dates；参数包盘后生成、天然滞后一天，开仓日「今天」
    通常不在日历里，此时按任务书取下一自然交易日（跳过周末）。节假日顺延后
    check_exits 的 overdue 分支会在尾盘兜底清仓，不会隔夜拖仓。
    """
    ds = [_day_key(x) for x in (p.get("trade_dates") or []) if _day_key(x)]
    d = _day_key(d)
    if d and d in ds and ds.index(d) + 1 < len(ds):
        return ds[ds.index(d) + 1]
    try:
        dt = datetime.datetime.strptime(d, "%Y%m%d")
        for _ in range(10):
            dt += datetime.timedelta(days=1)
            if dt.weekday() < 5:
                return dt.strftime("%Y%m%d")
    except Exception:
        pass
    return None          # 极端情况仍由 held_trade_days==1 兜底


def _path_exists(path):
    """用 open() 探测文件是否存在（不用 os，兼容 Ptrade 禁 os 沙箱）。"""
    try:
        f = open(path, "r")
        f.close()
        return True
    except Exception:
        return False


def _atomic_replace(tmp, path):
    """读 .tmp 再覆盖写目标（不用 os.replace，兼容禁 os 沙箱）。"""
    try:
        f = open(tmp, "r")
        try:
            payload = f.read()
        finally:
            f.close()
        f = open(path, "w")
        try:
            f.write(payload)
        finally:
            f.close()
        return True
    except Exception:
        return False


def _unlink(path):
    """禁 os 时无法真正删除文件，退而清空内容，避免残留被误读。"""
    try:
        f = open(path, "w")
        try:
            f.write("")
        finally:
            f.close()
    except Exception:
        pass


def ledger_path():
    try:
        return get_research_path().rstrip("/") + "/" + POSITION_LEDGER_FILE
    except Exception:
        return None


def normalize_ledger(d):
    """重启读回时补齐 LEDGER_FIELDS，兼容旧版账本 / 手工编辑过的文件。

    硬性要求 3：账本 9 个字段必须恒存在；缺字段只补默认值，不改写已有值。
    """
    out = {}
    p = STATE.get("params") or {}
    default_day = str(p.get("last_data_date") or today_str())
    for code, row in (d or {}).items():
        if not isinstance(row, dict):
            continue
        code = norm_code(code)
        r = dict(row)
        r["code"] = code
        if r.get("etf"):
            r["etf"] = norm_code(r["etf"])
        r.setdefault("kind", "etf")
        r.setdefault("name", None)
        r.setdefault("etf", code if r["kind"] == "etf" else None)
        r.setdefault("sector", r["name"])
        r.setdefault("open_date", default_day)
        r.setdefault("entry_px", 0.0)
        r.setdefault("buy_entries", 1)
        r.setdefault("in_buy_signal", True)
        r.setdefault("exit_date", None)
        r.setdefault("simulated", False)
        r.setdefault("rebuilt", False)
        missing = [k for k in LEDGER_FIELDS if k not in row]
        if missing:
            log.info("[持仓台账] %s 旧账本补齐字段：%s" % (code, "/".join(missing)))
        out[code] = r
    return out


def load_ledger():
    """启动读回。文件损坏必须显式告警，绝不静默当成空仓。"""
    # ledger_state：ok=文件正常（含合法空仓 {}）；missing/corrupt=需用券商持仓重建
    STATE["ledger_state"] = "missing"
    path = ledger_path()
    if not path:
        return {}
    try:
        if not _path_exists(path):
            return {}
        f = open(path, "r")
        try:
            raw = f.read()
        finally:
            f.close()
        if not raw.strip():
            return {}
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError("台账根节点不是对象")
        STATE["ledger_state"] = "ok"
        return normalize_ledger(d)
    except Exception as e:
        STATE["ledger_state"] = "corrupt"
        log.error("[持仓台账] !! 读取/解析失败（%s: %s）；本次改用券商真实持仓重建，"
                  "开仓日与买入信号次数会丢失，请检查 %s"
                  % (type(e).__name__, e, path))
        return {}


def _backtest_discard_prior_research():
    """回测每次启动都是新账户，不沿用上一轮研究目录残留。

    Ptrade 研究界面经常删不掉、改不动 position_ledger.json / a_pass_day.json。
    这里不读旧文件，并尽量覆盖写成空。实盘和模拟盘要跨日保留台账，不走这里。
    is_trade 判断不出是否回测时也不动文件，避免误清空实盘。
    """
    if _engine_is_backtest() is not True:
        return False
    STATE["bt_fresh_state"] = True
    STATE["a_pass_hist_mem"] = {}
    STATE["positions"] = {}
    STATE["ledger_state"] = "ok"
    STATE["obs_holdings"] = {}
    STATE["obs_saved_refs"] = {}
    STATE["obs_sessions"] = []
    STATE["obs_height_close_done"] = None
    STATE["sold_qty_today"] = {}
    STATE["sold_reason_today"] = {}
    STATE["rebuy_meta"] = {}
    STATE["half_rebuy_done"] = False
    STATE["early_gate"] = None
    STATE["exit_signaled"] = {}
    STATE["no_rebuy"] = {}
    STATE["bought_today"] = False
    STATE["orders"] = 0
    ledger_ok = save_ledger()
    hist_ok = research_write_json(A_PASS_DAY_FILE, {"days": {}})
    obs_ok = research_write_json(OBS_STATE_FILE, {
        "holdings": {}, "saved_refs": {}, "sessions": [], "height_close_done": None})
    intra_ok = research_write_json(INTRADAY_STATE_FILE, {"day": ""})
    log.info("[启动] 回测按新账户启动，已丢弃上一轮台账（文件覆盖%s）、买入历史（文件覆盖%s）、观察状态（文件覆盖%s）和盘中状态（文件覆盖%s）"
             % ("成功" if ledger_ok else "失败，本次仍按空仓",
                "成功" if hist_ok else "失败，本次仍不读旧记录",
                "成功" if obs_ok else "失败，本次仍不读旧观察",
                "成功" if intra_ok else "失败，本次仍不读旧盘中状态"))
    return True


def save_ledger():
    """直接覆盖写台账（Ptrade 禁 os，无法 os.replace / 删 .tmp，故不走临时文件）。

    写失败每次都告警（不能只报一次），否则「重启不丢」变成静默失效。
    """
    path = ledger_path()
    if not path:
        return False
    try:
        payload = json.dumps(STATE.get("positions") or {}, ensure_ascii=False)
        f = open(path, "w")
        try:
            f.write(payload)
        finally:
            f.close()
        return True
    except Exception as e:
        log.error("[持仓台账] !! 写研究环境失败（%s: %s）；重启后将用券商真实持仓重建"
                  % (type(e).__name__, e))
        return False


def save_obs_state():
    """观察持仓和跟踪会话落盘。写失败只打日志，不打断买卖。"""
    return research_write_json(OBS_STATE_FILE, {
        "holdings": STATE.get("obs_holdings") or {},
        "saved_refs": STATE.get("obs_saved_refs") or {},
        "sessions": STATE.get("obs_sessions") or [],
        "height_close_done": STATE.get("obs_height_close_done"),
        "updated": today_str(),
    })


def load_obs_state():
    """实盘启动读回观察状态。文件缺失或损坏时从空开始，再按台账补登记持仓。"""
    data = research_read_json(OBS_STATE_FILE)
    if not isinstance(data, dict):
        return False
    holdings = data.get("holdings")
    saved = data.get("saved_refs")
    sessions = data.get("sessions")
    if isinstance(holdings, dict):
        STATE["obs_holdings"] = holdings
    if isinstance(saved, dict):
        STATE["obs_saved_refs"] = saved
    if isinstance(sessions, list):
        STATE["obs_sessions"] = [s for s in sessions if isinstance(s, dict)]
    if data.get("height_close_done"):
        STATE["obs_height_close_done"] = data.get("height_close_done")
    log.info("[接回观察] 已读回观察状态：持仓%d 会话%d"
             % (len(STATE.get("obs_holdings") or {}),
                len(STATE.get("obs_sessions") or [])))
    return True


def _intraday_payload():
    eg = STATE.get("early_gate")
    if isinstance(eg, tuple):
        eg = [eg[0], eg[1]]
    return {
        "day": today_str(),
        "sold_qty_today": STATE.get("sold_qty_today") or {},
        "sold_reason_today": STATE.get("sold_reason_today") or {},
        "rebuy_meta": STATE.get("rebuy_meta") or {},
        "half_rebuy_done": bool(STATE.get("half_rebuy_done")),
        "half_rebuy_retry_flat": bool(STATE.get("half_rebuy_retry_flat")),
        "early_gate": eg,
        "exit_signaled": STATE.get("exit_signaled") or {},
        "no_rebuy": STATE.get("no_rebuy") or {},
        "bought_today": bool(STATE.get("bought_today")),
        "orders": int(STATE.get("orders") or 0),
        "buy_oids": STATE.get("buy_oids") or {},
    }


def save_intraday_state():
    """实盘当日卖出、早判、接回和订单计数落盘。回测不写，避免下一轮读到上一轮。"""
    if _engine_is_backtest() is True:
        return False
    return research_write_json(INTRADAY_STATE_FILE, _intraday_payload())


def load_intraday_state():
    """实盘启动/盘前读回当日盘中状态。不是今天的文件不采用。"""
    if _engine_is_backtest() is True:
        return False
    data = research_read_json(INTRADAY_STATE_FILE)
    if not isinstance(data, dict):
        return False
    if str(data.get("day") or "") != today_str():
        return False
    if isinstance(data.get("sold_qty_today"), dict):
        STATE["sold_qty_today"] = dict(data.get("sold_qty_today") or {})
    if isinstance(data.get("sold_reason_today"), dict):
        STATE["sold_reason_today"] = dict(data.get("sold_reason_today") or {})
    if isinstance(data.get("rebuy_meta"), dict):
        STATE["rebuy_meta"] = dict(data.get("rebuy_meta") or {})
    STATE["half_rebuy_done"] = bool(data.get("half_rebuy_done"))
    STATE["half_rebuy_retry_flat"] = bool(data.get("half_rebuy_retry_flat"))
    eg = data.get("early_gate")
    if isinstance(eg, (list, tuple)) and len(eg) >= 2:
        STATE["early_gate"] = (str(eg[0]), eg[1])
        try:
            g.early_gate = STATE["early_gate"]
        except Exception:
            pass
    if isinstance(data.get("exit_signaled"), dict):
        STATE["exit_signaled"] = dict(data.get("exit_signaled") or {})
    if isinstance(data.get("no_rebuy"), dict):
        STATE["no_rebuy"] = dict(data.get("no_rebuy") or {})
    STATE["bought_today"] = bool(data.get("bought_today"))
    STATE["orders"] = int(data.get("orders") or 0)
    try:
        g.orders = STATE["orders"]
    except Exception:
        pass
    if isinstance(data.get("buy_oids"), dict):
        STATE["buy_oids"] = dict(data.get("buy_oids") or {})
    STATE["day_bought"] = bool(STATE.get("positions")) or bool(STATE.get("bought_today"))
    log.info("[启动] 已读回当日盘中状态：卖出%d 早判=%s 接回=%s 订单%d"
             % (len(STATE.get("sold_qty_today") or {}),
                STATE.get("early_gate"),
                "已完成" if STATE.get("half_rebuy_done") else "未完成",
                STATE.get("orders") or 0))
    return True


def _clear_intraday_memory():
    STATE["sold_qty_today"] = {}
    STATE["sold_reason_today"] = {}
    STATE["rebuy_meta"] = {}
    STATE["half_rebuy_done"] = False
    STATE["half_rebuy_retry_flat"] = False
    STATE["early_gate"] = None
    STATE["exit_signaled"] = {}
    STATE["no_rebuy"] = {}
    STATE["bought_today"] = False
    STATE["orders"] = 0
    STATE["buy_oids"] = {}
    try:
        g.early_gate = None
        g.orders = 0
    except Exception:
        pass


def _universe_codes():
    """策略股票池 → (全部代码集合, ETF 代码集合)；params 与 board_map 取并集。"""
    p = STATE.get("params") or {}
    board = STATE.get("board_map") or {}
    allc, etfs = set((p.get("stocks") or {}).keys()), set((p.get("etf") or {}).keys())
    for sec in list(p.get("sectors") or []) + list(board.get("sectors") or []):
        allc.update(sec.get("codes") or [])
        for m in sec.get("members") or []:
            if isinstance(m, dict) and m.get("code"):
                allc.add(m["code"])
        if sec.get("etf"):
            etfs.add(sec["etf"])
    allc.update(etfs)
    return allc, etfs


def holding_kind(code, etf_codes=None):
    """券商持仓代码 → 'etf' / 'stock' / None（非股票基金类，不纳入策略）。

    映射表里的 ETF 优先；其余按代码段：沪 60/68、深 00/30、北交 → 个股（按打股规则卖）；
    沪 50/51/52/56/58、深 15/16/18 → 场内基金（按 ETF 规则卖）；
    逆回购 / 债券 / 可转债等其它代码 → None。
    """
    code = norm_code(code)
    if etf_codes and code in etf_codes:
        return "etf"
    raw = str(code).upper()
    bare = raw.split(".")[0][-6:]
    sfx = raw.split(".")[-1] if "." in raw else ""
    if sfx == "BJ" or (sfx not in ("SS", "SH", "SZ") and bare.startswith(BJ_PREFIX)):
        return "stock"
    if sfx in ("SS", "SH"):
        if bare.startswith(("60", "68")):
            return "stock"
        if bare.startswith(("50", "51", "52", "56", "58")):
            return "etf"
        return None
    if sfx == "SZ":
        if bare.startswith(("00", "30")):
            return "stock"
        if bare.startswith(("15", "16", "18")):
            return "etf"
        return None
    return None


def is_etf_code(code, etf_codes=None):
    """是否场内 ETF / 基金（可买；不受三大指数股票白名单限制）。"""
    return holding_kind(code, etf_codes) == "etf"


def stock_index_group(code):
    """个股所属指数组：上证指数 / 深证指数 / 创业板指数；不合规则 None。

    对齐 B 策略 _eod_stock_index_group：不含科创板 688、不含北交所。
    """
    raw = str(code or "").upper().strip()
    if not raw:
        return None
    bare = raw.split(".")[0][-6:]
    sfx = raw.split(".")[-1] if "." in raw else ""
    is_sh = sfx in ("SS", "SH", "XSHG")
    is_sz = sfx in ("SZ", "XSHE")
    if is_sz and bare.startswith(("300", "301")):
        return "创业板指数"
    if is_sz and bare.startswith(("000", "001", "002", "003")):
        return "深证指数"
    if is_sh and bare.startswith(("600", "601", "603", "605")):
        return "上证指数"
    return None


def buy_universe_block_reason(code, etf_codes=None):
    """新开仓标的资格：ETF 放行；股票须在三大指数代码段；禁 688/北交所等。"""
    if not code:
        return "无标的代码"
    if is_etf_code(code, etf_codes):
        return None
    raw = str(code).upper()
    bare = raw.split(".")[0][-6:]
    if bare.startswith("688"):
        return "%s 禁科创板688" % code
    if stock_index_group(code):
        return None
    return "%s 不属于上证/深证/创业板指数股票范围" % code


def tradable_for_buy(code, etf_codes=None):
    return buy_universe_block_reason(code, etf_codes) is None


def price_tick(code):
    """交易所最小价差：A 股个股 0.01 元；场内 ETF 常见 0.001 元。"""
    return 0.001 if holding_kind(code) == "etf" else 0.01


def round_limit_px(code, raw, side="sell"):
    """限价按最小价差取整。卖向下、买向上，兼顾成交与价差校验。

    例：个股 raw=92.837 → 卖 92.83 / 买 92.84。未取整会触发券商
    [120161][校验最小价差失败]。
    """
    px = fnum(raw)
    if px <= 0:
        return None
    tick = price_tick(code)
    n = px / tick
    if side == "buy":
        v = math.ceil(n - 1e-12) * tick
    else:
        v = math.floor(n + 1e-12) * tick
    if v <= 0:
        v = tick
    decimals = 3 if tick < 0.005 else 2
    return round(v + 1e-12, decimals)


def _broker_pos(positions, code):
    """按代码取券商持仓，兼容 .SS/.XSHG、.SZ/.XSHE。"""
    if positions is None or not hasattr(positions, "get"):
        return None
    rp = positions.get(code)
    if rp is not None and fnum(getattr(rp, "amount", None)
                               or getattr(rp, "total_amount", None) or 0) > 0:
        return rp
    want = norm_code(code)
    bare, _dot, sfx = str(want).partition(".")
    alt = {"SS": ("XSHG", "SH"), "SZ": ("XSHE",)}.get(sfx, ())
    for a in (sfx,) + alt:
        other = positions.get(bare + "." + a)
        if other is None:
            continue
        if rp is None or fnum(getattr(other, "amount", None)
                              or getattr(other, "total_amount", None) or 0) > 0:
            rp = other
            if fnum(getattr(rp, "amount", None)
                    or getattr(rp, "total_amount", None) or 0) > 0:
                break
    return rp


def _broker_rows(context):
    """券商持仓 → [(code, amount, enable_amount|None, cost)]；读不到返回 None。"""
    try:
        pf = getattr(context, "portfolio", None) if context is not None else None
        if pf is None:
            pf = getattr(g, "portfolio", None)
        positions = getattr(pf, "positions", None)
    except Exception:
        return None
    if positions is None or not hasattr(positions, "items"):
        return None
    out = []
    for code, pos in positions.items():
        amt = fnum(getattr(pos, "amount", None) or getattr(pos, "total_amount", None) or 0)
        if amt <= 0:
            continue
        ea = getattr(pos, "enable_amount", None)
        ea = None if ea is None else fnum(ea)
        cost = fnum(getattr(pos, "cost_basis", None) or getattr(pos, "avg_cost", None) or 0)
        out.append((norm_code(code), amt, ea, cost))
    return out


def adopt_row(code, amt, enable_amt, cost, etf_codes, p):
    """把一笔券商持仓（含手工买入）变成台账行；不纳入策略的代码返回 None。

    当日买入判定：可卖数量 < 持仓数量（T+1 冻结）。
      个股  当日买 → 开仓日今天、次日必卖；非当日买 → 视作昨日开仓、今天必卖
      ETF   当日买 → 开仓日今天（当天不判卖）；非当日买 → 视作昨日开仓，①~⑤ 今天起照常
    """
    kind = holding_kind(code, etf_codes)
    if kind is None:
        return None
    day = today_str()
    prev = _prev_trade_day() or str(p.get("last_data_date") or day)
    bought_today = enable_amt is not None and enable_amt < amt
    open_date = day if bought_today else prev
    if kind == "stock":
        exit_date = next_trade_day(day, p) if bought_today else day
    else:
        exit_date = None
    return {
        "code": code, "kind": kind, "name": None, "sector": None,
        "etf": code if kind == "etf" else None,
        "entry_px": round(cost, 4) if cost > 0 else 0.0,
        "open_date": open_date, "exit_date": exit_date,
        "buy_entries": 1, "in_buy_signal": True,
        "rebuilt": True, "adopted": True, "simulated": False,
    }


def rebuild_from_portfolio(context):
    """台账丢失时用券商真实持仓重建（含手工买入的票）。"""
    p = STATE.get("params") or {}
    out = {}
    rows = _broker_rows(context)
    if not rows:
        return out
    _allc, etf_codes = _universe_codes()
    skipped = []
    for code, amt, ea, cost in rows:
        row = adopt_row(code, amt, ea, cost, etf_codes, p)
        if row is None:
            skipped.append(code)
            continue
        out[code] = row
    if skipped:
        log.info("[持仓台账] 券商持仓中 %d 只非股票/场内基金（逆回购、债券等），不纳入：%s"
                 % (len(skipped), "、".join(skipped[:8])))
    return out


def adopt_broker_positions(context):
    """每次判卖前：券商里有、台账里没有的持仓（手工买入 / 外部转入）一律收进台账按策略卖。

    当日已判卖过的代码不再收（TRADE_ENABLE=False 下模拟卖出后会被移出台账，避免反复收回刷屏）。
    """
    rows = _broker_rows(context)
    if not rows:
        return 0
    pos_map = STATE.setdefault("positions", {})
    p = STATE.get("params") or {}
    _allc, etf_codes = _universe_codes()
    today = today_str()
    added = []
    for code, amt, ea, cost in rows:
        if code in pos_map or STATE["exit_signaled"].get(today + "|" + code):
            continue
        row = adopt_row(code, amt, ea, cost, etf_codes, p)
        if row is None:
            continue
        pos_map[code] = row
        sec_nm = _sector_name_for_code(code, row.get("etf"))
        if sec_nm:
            row["sector"] = row["name"] = sec_nm
        try:
            obs_register_holding(code, sector=sec_nm, manual=True)
        except Exception as e:
            log.info("[接回观察] %s 手工纳入后启动观察失败：%s" % (code, e))
        added.append("%s(%s%s)" % (code, "ETF" if row["kind"] == "etf" else "个股",
                                   "·今日买" if row["open_date"] == today else ""))
    if added:
        save_ledger()
        log.info("[持仓台账] 收入券商持仓（含手工买入）%d 笔，按策略规则判卖：%s"
                 % (len(added), "、".join(added[:8])))
    return len(added)


def reconcile_ledger(context):
    """实盘：台账与券商持仓对账（每次判卖前跑）。

    · 开仓日早于今天、无挂起卖单、券商持仓为 0 → 买单当日未成交（或已在外部卖掉），移除
      （否则会被当持仓去下 0 股卖单、占订单额度，且 buy_block_reason 永久拦截买回）
    · 开仓价按券商成本价校正（登记用的是委托限价），每天一次
    读不到持仓接口（None）一律不动。
    """
    pos_map = STATE.get("positions") or {}
    if not pos_map:
        return
    today = today_str()
    try:
        pf = getattr(context, "portfolio", None) if context is not None else None
        real = getattr(pf, "positions", None)
    except Exception:
        real = None
    changed = False
    zero = STATE.setdefault("zero_seen", {})
    minute = datetime.datetime.now().strftime("%Y%m%d %H:%M")
    for code, pos in list(pos_map.items()):
        if pos.get("simulated") or pos.get("exit_pending"):
            continue
        amt = held_amount(context, code)
        if amt is None:
            continue
        if amt > 0:
            zero.pop(code, None)
        if amt <= 0 and str(pos.get("open_date") or today) < today:
            n, at = zero.get(code, (0, ""))
            if at[:8] != minute[:8]:
                n = 0
            if at != minute:
                n += 1
                zero[code] = (n, minute)
            if n < ZERO_CONFIRM_TIMES:
                continue        # 防止券商持仓偶发读空时误删台账
            zero.pop(code, None)
            pos_map.pop(code, None)
            _after_ledger_removed(code)
            changed = True
            log.error("[持仓台账] !! %s 台账有仓但券商持仓为 0（买单未成交或已在外部卖出），移除"
                      % code)
            continue
        # 开仓价持续按券商成本校正，直到对上；当天后开的仓也要改。已对齐的不改写。
        if real is not None and hasattr(real, "get"):
            rp = _broker_pos(real, code)
            cp = fnum(getattr(rp, "cost_basis", None) or getattr(rp, "avg_cost", None) or 0) \
                if rp is not None else 0.0
            if cp > 0 and abs(cp - fnum(pos.get("entry_px"))) > 1e-6:
                log.info("[持仓台账] %s 开仓价按券商成本价校正 %.4f → %.4f"
                         % (code, fnum(pos.get("entry_px")), cp))
                pos["entry_px"] = cp
                changed = True
    if changed:
        save_ledger()


def cancel_unfilled_buys(context, hm="14:45"):
    """14:45 撤掉当天策略挂出、仍未成交的买单。"""
    if not TRADE_ENABLE:
        return
    today = today_str()
    for code, pos in list((STATE.get("positions") or {}).items()):
        oid = pos.get("buy_oid")
        if not oid or pos.get("simulated") or str(pos.get("open_date")) != today:
            continue
        try:
            o = get_order(oid)
        except Exception as e:
            log.error("[下单 %s] 查询 %s 买单失败：%s" % (hm, code, e))
            continue
        if isinstance(o, (list, tuple)):
            o = o[0] if o else None
        if o is None:
            continue
        status = str(getattr(o, "status", ""))
        if status in ("6", "9"):
            # 已撤 / 废单：交给 14:50 清理台账
            pos["buy_cancel_day"] = today
            save_ledger()
            continue
        # 0 未报 / 1 待报 / 2 已报 / 7 部成 / + 已受理 / C 正报 / V 已确认
        if status not in ("0", "1", "2", "7", "+", "-", "C", "V"):
            continue
        try:
            cancel_order(o)
        except Exception as e:
            log.error("[下单 %s] 撤销 %s 未成交买单失败：%s" % (hm, code, e))
            continue
        pos["buy_cancel_day"] = today
        save_ledger()
        log.info("[下单 %s] %s 买单未全部成交，已撤单" % (hm, code))


def drop_unfilled_buys(context, hm="14:50"):
    """撤单后确认：完全没成交的买单当天移出台账。"""
    if not TRADE_ENABLE:
        return
    today = today_str()
    pos_map = STATE.get("positions") or {}
    for code, pos in list(pos_map.items()):
        if pos.get("buy_cancel_day") != today:
            continue
        amt = held_amount(context, code)
        if amt is None:
            continue
        pos.pop("buy_cancel_day", None)
        if amt <= 0:
            pos_map.pop(code, None)
            _after_ledger_removed(code, unfilled=True)
            log.info("[持仓台账 %s] %s 买单未成交已撤，移出台账" % (hm, code))
        else:
            log.info("[持仓台账 %s] %s 买单部分成交 %.0f 股/份，保留台账" % (hm, code, amt))
        save_ledger()


def resell_pending(context, hm="14:50"):
    """14:50 定点跟进尾盘卖单。"""
    if not TRADE_ENABLE:
        return
    end = datetime.datetime.now() + datetime.timedelta(seconds=60)
    while STATE.get("exit_busy") and datetime.datetime.now() < end:
        pass
    follow_eod_sells(context, hm)


def follow_eod_sells(context, hm):
    """14:45 之后跟进当天已决定的卖单：被拒、未提交或挂单过久时重挂。"""
    if not TRADE_ENABLE or STATE.get("exit_busy"):
        return
    if today_str() not in (STATE.get("eod_done"), getattr(g, "eod_done", None)):
        return
    STATE["exit_busy"] = True
    try:
        _follow_eod_sells(context, hm)
    finally:
        STATE["exit_busy"] = False


def _follow_eod_sells(context, hm):
    pos_map = STATE.get("positions") or {}
    today = today_str()
    STATE["exit_minute"] = today + " " + str(hm)[-5:]
    todo = [c for c, ps in pos_map.items()
            if str(ps.get("exit_pending") or "") == today and not ps.get("simulated")]
    if not todo:
        return
    snaps = get_snaps(todo)
    dirty = False
    for code in todo:
        pos = pos_map.get(code) or {}
        amt = held_amount(context, code)
        if amt is None:
            continue
        if amt <= 0:
            if not _pending_zero_confirmed(code):
                continue
            pos_map.pop(code, None)
            _after_ledger_removed(code)
            dirty = True
            log.info("[持仓台账] %s 卖单已成交（券商持仓连续为 0），移除" % code)
            continue
        _pending_zero_reset(code)
        tries = int(pos.get("eod_n") or 0) if pos.get("eod_day") == today else 0
        if tries >= EOD_RETRY_MAX:
            continue
        opens = _iter_open_sell_orders(code)
        if opens is None:
            continue
        snap = snaps.get(code)
        last = num(pick(snap, ("last_px", "last", "close", "price")))
        now_s = datetime.datetime.now().strftime("%Y%m%d %H:%M")
        if opens:
            if pos.get("chasing") == today:
                if _chase_or_wait(code, pos, opens, snap):
                    dirty = True
                continue
            waited = _minutes_since(pos.get("sell_at"))
            px = fnum(pos.get("sell_px"))
            if waited is None or waited < EOD_CHASE_MIN or px <= 0 or not last or last >= px:
                continue
            done = 0
            for o in opens:
                try:
                    cancel_order(o)
                    done += 1
                except Exception as e:
                    log.error("[卖出 %s] %s 尾盘撤单失败：%s" % (hm, code, e))
            if done:
                pos["chasing"], pos["chase_at"] = today, now_s
                dirty = True
                log.info("[卖出 %s] %s 尾盘卖单 %.3f 挂出 %d 分钟未成交（现价 %.3f），已撤单"
                         % (hm, code, px, waited, last))
            continue
        if pos.get("eod_unsent") != today:
            o = _order_info(pos.get("sell_oid"))
            if _order_live(o):
                continue
            if o is not None and str(getattr(o, "status", "")) == "8" \
                    and fnum(pos.get("sell_qty")) >= amt:
                continue
        ea = sellable_amount(context, code)
        if ea is not None and ea <= 0:
            continue            # 撤单尚未释放冻结股份
        pos["eod_day"], pos["eod_n"] = today, tries + 1
        dirty = True
        reason = "尾盘重挂（原因：%s）" % (pos.get("exit_reason") or "未记录")
        if try_sell(code, last or pos.get("entry_px"), reason, hm, context, replace=True):
            for k in ("resell_day", "half_day", "chasing", "eod_unsent"):
                pos.pop(k, None)
            _mark_sell_sent(code, pos)
        else:
            pos["eod_unsent"] = today
            if tries + 1 >= EOD_RETRY_MAX:
                log.error("[卖出 %s] !! %s 尾盘重挂失败，将于下一交易日补卖" % (hm, code))
    if dirty:
        save_ledger()


def register_buy(code, kind, entry_px, sector=None, etf=None, simulated=False):
    """买入委托提交（或模拟买入）后登记；开仓日即「第 1 次进入买入条件」。

    账本字段对齐 WORKBUDDY_FIX_SELL.md：code / kind / name(板块名) / etf /
    open_date / entry_px / buy_entries / in_buy_signal / exit_date。
    同一标的只保留一条仓；打股记 exit_date=下一交易日（日历滞后时为 None，
    由 check_exits 用 held_trade_days==1 兜底）。
    """
    if not code or not entry_px:
        return
    p = STATE.get("params") or {}
    day = today_str()
    STATE["positions"][code] = {
        "code": code, "kind": kind, "name": sector, "sector": sector,
        "etf": etf or (code if kind == "etf" else None),
        "open_date": day, "entry_px": round(fnum(entry_px), 4),
        "buy_entries": 1, "in_buy_signal": True,
        "exit_date": next_trade_day(day, p) if kind == "stock" else None,
        "rebuilt": False, "simulated": bool(simulated),
    }
    oid = (STATE.get("buy_oids") or {}).pop(code, None)
    if oid and not simulated:
        STATE["positions"][code]["buy_oid"] = str(oid)
    save_ledger()
    STATE["bought_today"] = True
    STATE["day_bought"] = True
    log.info("[持仓台账] 登记 %s（%s%s）板块 %s 开仓价 %.4f，开仓日=第1次进入买入条件，"
             "预定次日必卖日 %s"
             % (code, kind, "·模拟" if simulated else "", sector or "未映射",
                fnum(entry_px), STATE["positions"][code]["exit_date"] or "由交易日推算"))
    try:
        obs_register_holding(code, sector=sector, manual=False)
    except Exception as e:
        log.info("[接回观察] 登记持仓失败：%s" % e)
    save_intraday_state()


def sell_tag(hm=None):
    """卖出侧日志前缀（硬性要求 4）。

    TRADE_ENABLE=False → 一律 `[卖出·模拟]`（卖出侧只允许这一前缀的日志）；
    True              → `[卖出 hm]`，保持实盘日志口径不变。
    运行时读 TRADE_ENABLE，不缓存，便于离线自测临时切换总开关。
    """
    if not TRADE_ENABLE:
        return "[卖出·模拟]"
    return "[卖出 %s]" % hm if hm else "[卖出]"


def _pending_zero_reset(code):
    (STATE.get("zero_seen") or {}).pop(code, None)


def _pending_zero_confirmed(code):
    """挂起清仓后：连续 ZERO_CONFIRM_TIMES 分钟读到持仓 0 才确认空仓。

    同一分钟重复读到 0 只计一次。读到非 0 由调用方清零。
    """
    zero = STATE.setdefault("zero_seen", {})
    minute = STATE.get("exit_minute") or datetime.datetime.now().strftime("%Y%m%d %H:%M")
    n, at = zero.get(code, (0, ""))
    if at[:8] != minute[:8]:
        n = 0
    if at != minute:
        n += 1
        zero[code] = (n, minute)
    if n < ZERO_CONFIRM_TIMES:
        log.info("[持仓台账] %s 挂起卖单后持仓读到 0（%d/%d），暂不移除台账"
                 % (code, n, ZERO_CONFIRM_TIMES))
        return False
    zero.pop(code, None)
    return True


def held_amount(context, code):
    """券商真实持仓数量；没有该标的返回 0，读不到持仓接口返回 None。"""
    try:
        pf = getattr(context, "portfolio", None) if context is not None else None
        if pf is None:
            pf = getattr(g, "portfolio", None)
        positions = getattr(pf, "positions", None)
        if positions is None or not hasattr(positions, "get"):
            return None
        rp = _broker_pos(positions, code)
        if rp is None:
            return 0.0
        return fnum(getattr(rp, "amount", None) or getattr(rp, "total_amount", None) or 0)
    except Exception:
        return None


def sellable_amount(context, code):
    """当前可卖数量（扣除 T+1 冻结与在途卖单）；读不到返回 None。"""
    try:
        pf = getattr(context, "portfolio", None) if context is not None else None
        if pf is None:
            pf = getattr(g, "portfolio", None)
        positions = getattr(pf, "positions", None)
        if positions is None or not hasattr(positions, "get"):
            return None
        rp = _broker_pos(positions, code)
        if rp is None:
            return 0.0
        ea = getattr(rp, "enable_amount", None)
        return None if ea is None else fnum(ea)
    except Exception:
        return None


def partial_sell_qty(code, amt, frac):
    """按比例卖出的股数，满足交易单位；拆不开（如只有 1 手）返回 0。

    主板/创业板：100 股整数倍；科创板 688：单笔 ≥200 股、1 股递增；北交所：≥100 股、1 股递增。
    """
    a = int(fnum(amt))
    if a <= 0:
        return 0
    raw = str(code).upper()
    bare = raw.split(".")[0][-6:]
    if bare.startswith("688"):
        q = max(int(a * frac), 200)
    elif raw.endswith(".BJ") or bare.startswith(BJ_PREFIX):
        q = max(int(a * frac), 100)
    else:
        q = (int(a * frac) // 100) * 100
    return q if 0 < q < a else 0


def try_sell(code, trigger_px, reason, hm, context=None, replace=False,
             sell_frac=1.0, qty=None):
    """卖出。sell_frac=1 清仓；0~1 为卖出比例（打股回落1%半仓用 0.5）；qty 指定股数。

    trigger_px 是收益口径成交价（③开仓价×1.10 / ⑥触发价）。
      False → 只打 `[卖出·模拟] 应卖出 …`，返回 True（不真下单、不占额度）
      True  → 用 order(code, -股数) 按数量卖出；清仓卖出全部可卖数量（含零股）。
              读不到持仓数量时才回退 order_target_value(code, 0)。
              限价 = price × (1 − SELL_BUFFER)
    订单上限：MAX_ORDERS_PER_DAY 只拦截买入，卖出只计数不拦截。
    """
    if not code:
        return False
    frac = max(0.0, min(1.0, fnum(sell_frac, 1.0)))
    if frac <= 0:
        return False
    if not TRADE_ENABLE:
        log.info("%s 应卖出 %s｜%s｜触发价口径 %.3f｜比例 %.0f%% ——TRADE_ENABLE=False 未真实下单"
                 % (sell_tag(hm), code, reason, fnum(trigger_px), frac * 100))
        return True
    s = get_snaps([code]).get(code)
    last = num(pick(s, ("last_px", "last", "close", "price")))
    base = fnum(trigger_px)
    if last and last > 0 and (base <= 0 or last < base):
        base = last
    if base <= 0:
        log.error("[卖出] %s 价格异常（trigger=%s last=%s），放弃"
                  % (code, trigger_px, last))
        return False
    px = clamp_limit_px(code, round_limit_px(code, base * (1 - SELL_BUFFER), side="sell"), s)
    if not px:
        log.error("[卖出] %s 限价异常（trigger=%s last=%s），放弃"
                  % (code, trigger_px, last))
        return False
    amt = held_amount(context, code)
    ea = sellable_amount(context, code)
    if amt is not None and amt <= 0:
        log.info("[卖出] %s 券商持仓为 0，不下卖单｜%s" % (code, reason))
        return False
    avail = ea if ea is not None else amt
    if avail is not None and avail <= 0:
        log.info("[卖出] %s 可卖为 0（在途卖单冻结），下个时点再试｜%s" % (code, reason))
        return False
    clear = frac >= 0.999 and qty is None
    if qty is not None:
        n = int(min(qty, avail)) if avail is not None else int(qty)
        label = "重挂"
    elif clear:
        n, label = int(avail or 0), "清仓"
    else:
        n, label = partial_sell_qty(code, amt, frac), "半仓"
        if n <= 0:
            n, label = int(avail or 0), "清仓"
            reason = reason + "（持仓不足以拆分→整笔清）"
        elif avail is not None and n > avail:
            n = int(avail)

    api = "order"
    try:
        if n > 0:
            oid = order(code, -n, limit_price=px)
        elif clear:
            api = "order_target_value"
            oid = order_target_value(code, 0, limit_price=px)
        else:
            log.error("[卖出] %s 读不到持仓数量，无法按比例卖出｜%s" % (code, reason))
            return False
    except Exception as e:
        log.error("[卖出] %s %s委托失败：%s｜%s" % (code, label, e, reason))
        return False
    if not oid:
        log.error("[卖出] %s 委托创建失败（%s 未返回订单号）｜%s" % (code, api, reason))
        return False
    STATE["orders"] = STATE.get("orders", 0) + 1
    try:
        g.orders = STATE["orders"]
    except Exception:
        pass
    STATE.setdefault("sell_sent", {})[code] = {
        "sell_px": px, "sell_at": datetime.datetime.now().strftime("%Y%m%d %H:%M"),
        "sell_oid": str(oid), "sell_qty": n}
    log.info("[卖出] %s委托 %s %s 限价 %s（触发价口径 %.3f｜%s）"
             % (label, code, ("%d 股" % n) if n > 0 else "全部", px, fnum(trigger_px), reason))
    return True


def stock_pullback_levels(b):
    """打股回落阈值 → (半仓%, 清仓%, 高开宽回落?).

    开盘相对昨收高开 ≥ STOCK_GAP_OPEN_PCT → 半仓/清仓改为 3%/4%；
    缺开盘或昨收 → 退回常态 1%/2%。
    """
    o = fnum((b or {}).get("o"))
    pc = fnum((b or {}).get("pc"))
    if o > 0 and pc > 0 and (o / pc - 1) * 100 >= STOCK_GAP_OPEN_PCT:
        return (STOCK_GAP_PULLBACK_PCT, STOCK_GAP_PULLBACK_CLEAR_PCT, True)
    return (STOCK_PULLBACK_PCT, STOCK_PULLBACK_CLEAR_PCT, False)


def stock_limitup_hold(pos, b):
    """当日触及过涨停、且现价距涨停价回落不足 5% → 返回涨停价（暂不卖）；否则 None。"""
    if not b:
        return None
    pc, hi, close = fnum(b.get("pc")), fnum(b.get("h")), fnum(b.get("c"))
    if pc <= 0 or hi <= 0 or close <= 0:
        return None
    code = (pos or {}).get("code") or ""
    stocks = (STATE.get("params") or {}).get("stocks") or {}
    nm = (stocks.get(code) or {}).get("name") or (pos or {}).get("name") or ""
    up = fnum(b.get("up_px"))
    if not (pc < up < pc * 2):
        up = round_limit_px(code, pc * (1 + limit_up_pct(code, nm) / 100.0), side="sell")
    if not up or not is_limit_up(pc, hi, hi, code, nm, up):
        return None
    if close > up * (1 - STOCK_LIMITUP_DROP_PCT / 100.0) + 1e-9:
        return up
    return None


def _confirm_exit(pos, kind, n=None):
    """盘中卖出防抖：同一 kind 连续 n 分钟成立才返回 True；kind 变了重新计。

    kind=None/"" → 清零计数。计数写在 pos['exit_confirm_kind/bars']。
    """
    if n is None:
        n = EXIT_CONFIRM_BARS
    if not kind:
        if pos is not None:
            pos["exit_confirm_kind"] = ""
            pos["exit_confirm_bars"] = 0
        return False
    prev = str((pos or {}).get("exit_confirm_kind") or "")
    bars = int((pos or {}).get("exit_confirm_bars") or 0)
    minute = STATE.get("exit_minute")
    last_at = str((pos or {}).get("exit_confirm_at") or "")
    if minute and last_at and last_at[:8] != minute[:8]:
        bars = 0          # 前一交易日留下的计数作废
    if minute and pos is not None and prev == kind and bars > 0 \
            and pos.get("exit_confirm_at") == minute:
        # 同一分钟内定时任务和盯盘各判一次，只计一分钟
        return bars >= n
    bars = bars + 1 if prev == kind else 1
    if pos is not None:
        pos["exit_confirm_kind"] = kind
        pos["exit_confirm_bars"] = bars
        if minute:
            pos["exit_confirm_at"] = minute
    return bars >= n


def eval_stock_exit(pos, b, days, eod):
    """⑥ 打股：仅开仓次日。返回 (reason, trigger_px, sell_frac) 或 None。

    · 常态：回落 ≥2% → 清仓；回落 ≥1% 且未半仓 → 卖 50%
    · 高开 ≥5%：回落 ≥4% → 清仓；回落 ≥3% 且未半仓 → 卖 50%
    · 盘中半仓/清仓：须连续 EXIT_CONFIRM_BARS 分钟条件成立才卖
      （计数在 pos['exit_confirm_*']；条件消失或切换则清零/重计）
    · 当日触及过涨停：现价须比涨停价低 ≥5%，之后才按上述条件卖（盘中、尾盘都适用）
    · 尾盘仍立即判定；涨停尾盘返回 None
    盘中用现价、不用最低价（避免先低后高误判）；已 half_sold 不再重复半仓。
    """
    px0 = fnum(pos.get("entry_px")) if pos else 0.0
    if days != 1 or not b or px0 <= 0:
        return None
    hi, lo, close = b.get("h"), b.get("l"), b.get("c")
    if hi is None or close is None or not hi:
        return None
    if stock_limitup_hold(pos, b):
        if not eod:
            _confirm_exit(pos, None)
        return None
    half_done = bool(pos.get("half_sold"))
    pb1, pb2, wide = stock_pullback_levels(b)
    trg1 = hi * (1 - pb1 / 100.0)
    trg2 = hi * (1 - pb2 / 100.0)
    tag = "高开宽回落" if wide else "冲高回落"

    if eod:
        code = (pos or {}).get("code") or ""
        nm = (pos or {}).get("name") or ""
        if is_limit_up(b.get("pc"), close, hi, code, nm, b.get("up_px")):
            # 涨停卖不掉 / 也不强平；持仓留到非涨停日再清
            return None
        if lo is None:
            return ("打股次日尾盘清（缺最低价，不判触及）", close, 1.0)
        if lo <= trg2:
            return ("打股次日%s%.0f%%清仓" % (tag, pb2), trg2, 1.0)
        if half_done:
            return ("打股次日半仓后尾盘清剩余", close, 1.0)
        if lo <= trg1:
            return ("打股次日回落%.0f%%→尾盘清仓（不隔夜）" % pb1, trg1, 1.0)
        return ("打股次日未回够→尾盘清", close, 1.0)

    # 盘中：清仓线优先于半仓线；均须连续 N 分钟确认
    if close <= trg2:
        if _confirm_exit(pos, "stock_clear"):
            return ("打股次日%s%.0f%%清仓" % (tag, pb2), trg2, 1.0)
        return None
    if (not half_done) and close <= trg1:
        if _confirm_exit(pos, "stock_half"):
            return ("打股次日%s%.0f%%卖半仓" % (tag, pb1), trg1, STOCK_HALF_SELL_FRAC)
        return None
    _confirm_exit(pos, None)
    return None


def eval_etf_exit(pos, sb, eb, b, fund, in_sig, days, eod, board_ohlc=None):
    """常规 ETF 仓 ①~⑤，按优先级返回 (reason, 成交价口径)；④ 原地更新信号状态。

    board_ohlc：实盘传严格等权 OHLC（sector_ohlc_ew），构造用例可不传。
    盘中（eod=False）：② 开仓次日回落2% + ③ 浮盈+10%；均须连续
    EXIT_CONFIRM_BARS 分钟确认。①④⑤ 仍只在尾盘（立即触发）。
    """
    px0 = fnum(pos.get("entry_px"))
    hi = b.get("h") if b else None
    close = b.get("c") if b else None
    if not eod:
        # 盘中：②（仅次日，现价≤最高×0.98）→ ③（最高相对开仓价+10%）
        # 现价不用最低价，避免早盘先砸后拉被误判成已回落。
        kind, hit = None, None
        if days == 1 and hi and close and hi > 0:
            trg = hi * (1 - ETF_NEXTDAY_PULLBACK_PCT / 100.0)
            if close <= trg:
                kind, hit = "etf_pb2", ("开仓次日冲高回落2%（盘中）", trg)
        if kind is None and hi and px0 and (hi / px0 - 1) * 100 >= TAKE_PROFIT_PCT:
            kind, hit = "etf_tp10", (
                "浮盈止盈+10%（日内最高价触及）",
                px0 * (1 + TAKE_PROFIT_PCT / 100.0))
        if kind is None:
            _confirm_exit(pos, None)
            return None
        if _confirm_exit(pos, kind):
            return hit
        return None

    ok, why = check_yin_pair(sb, eb, board_ohlc)           # ①
    if ok:
        return ("阴柱双杀（%s）" % why, close or px0)

    # ② 仅开仓次日。定稿 40-43 行「须先见当日最高价，再回落」在日线口径下
    # 等价于 close <= high×0.98：只看收盘与最高、不看最低价，
    # 因此「先低后高」（收盘贴近最高）不会触发，避免振幅被误判成冲高回落。
    if days == 1 and hi and close and hi > 0:
        trg = hi * (1 - ETF_NEXTDAY_PULLBACK_PCT / 100.0)
        if close <= trg:
            return ("开仓次日收盘相对最高价回落2%", trg)

    if hi and px0 and (hi / px0 - 1) * 100 >= TAKE_PROFIT_PCT:   # ③
        return ("浮盈止盈+10%", px0 * (1 + TAKE_PROFIT_PCT / 100.0))

    # ④ 先离开再进入才算第2次；in_sig is None（缺 K/fund）→ 不改状态、不误计
    if in_sig is not None:
        was_in = bool(pos.get("in_buy_signal", True))
        entries = int(pos.get("buy_entries") or 1)
        if in_sig and not was_in:
            entries += 1
        pos["buy_entries"] = entries
        pos["in_buy_signal"] = in_sig
        if in_sig and entries >= 2 and days is not None and days >= 1:
            return ("第%d次%s→尾盘卖" % (entries, RE_ENTRY_TAG), close or px0)

    # ⑤ 定稿 49 行原文「大单比与股价均下穿」；Ptrade 侧与 diary_v6 第 965-978 行
    # 同一判定：板块当日 fund<0（大单比/资金转负）且 ETF 当日跌（股价下穿）。
    # 当日 fund 不可用 → 不触发（守 P1-4，不拿昨日 fund 顶替）。
    etf_r = eb["pct"] if eb else (b.get("ret") if b else None)
    if fund is not None and fund < 0 and etf_r is not None and etf_r < 0:
        return ("双下穿·大单比与股价均下穿（fund%+.2f亿/ETF%+.2f%%）"
                % (fund, etf_r), close or px0)
    return None


def _iter_open_sell_orders(code):
    """同标的未成卖单列表；API 不可用返回 None（调用方应保守等待，勿当 0 笔重挂）。"""
    try:
        orders = get_open_orders(code)
    except NameError:
        return None
    except TypeError:
        try:
            orders = get_open_orders()
        except Exception:
            return None
    except Exception:
        return None
    if not orders:
        return []
    olist = list(orders.values()) if isinstance(orders, dict) else list(orders)
    out = []
    for o in olist:
        try:
            sec = (getattr(o, "symbol", None) or getattr(o, "security", None)
                   or getattr(o, "code", None))
            if sec and norm_code(sec) != norm_code(code):
                continue
            amt = getattr(o, "amount", None)
            if amt is not None and fnum(amt) > 0:
                continue        # 正数=买单
            out.append(o)
        except Exception:
            pass
    return out


def _cancel_open_sell_orders(code):
    """尾盘补卖前尝试撤销同标的未成卖单，释放冻结股份（无此 API 时静默跳过）。"""
    olist = _iter_open_sell_orders(code)
    if not olist:
        return 0
    n = 0
    for o in olist:
        try:
            cancel_order(o)
            n += 1
        except Exception:
            pass
    if n:
        log.info("[卖出] 撤销 %s 未成卖单 %d 笔，准备尾盘重挂" % (code, n))
    return n


def _minutes_since(stamp):
    """'YYYYMMDD HH:MM' 距现在的交易分钟数（扣除午休）；无效返回 None。"""
    try:
        t0 = datetime.datetime.strptime(str(stamp), "%Y%m%d %H:%M")
    except Exception:
        return None
    now = datetime.datetime.now()
    if t0.date() != now.date():
        return None
    a = t0.hour * 60 + t0.minute
    b = now.hour * 60 + now.minute
    lunch = max(0, min(b, 13 * 60) - max(a, 11 * 60 + 30))
    return b - a - lunch


def _chase_sell(code, pos, opens, snap):
    """盘中在途卖单超时且现价已低于挂单价 → 撤单，下一分钟重挂。返回是否已撤。"""
    today = today_str()
    n = int(pos.get("chase_n") or 0) if pos.get("chase_day") == today else 0
    if n >= SELL_CHASE_MAX:
        return False
    waited = _minutes_since(pos.get("sell_at"))
    px = fnum(pos.get("sell_px"))
    last = fnum(pick(snap, ("last_px", "last", "close", "price")))
    if waited is None or waited < SELL_CHASE_MIN or px <= 0 or last <= 0 or last >= px:
        return False
    done = 0
    for o in opens:
        try:
            cancel_order(o)
            done += 1
        except Exception as e:
            log.error("[卖出] %s 追价撤单失败：%s" % (code, e))
    if not done:
        return False
    pos["chase_day"], pos["chase_n"], pos["chasing"] = today, n + 1, today
    pos["chase_at"] = datetime.datetime.now().strftime("%Y%m%d %H:%M")
    log.info("[卖出] %s 卖单 %.3f 挂出 %d 分钟未成交（现价 %.3f），已撤单，稍后重挂（第 %d/%d 次）"
             % (code, px, waited, last, n + 1, SELL_CHASE_MAX))
    return True


def _mark_sell_sent(code, pos):
    sent = (STATE.get("sell_sent") or {}).pop(code, None)
    if sent and pos is not None:
        pos.update(sent)


def _order_info(oid):
    """按订单号取 Order 对象；取不到返回 None。"""
    if not oid:
        return None
    try:
        o = get_order(oid)
    except Exception:
        return None
    if isinstance(o, (list, tuple)):
        o = o[0] if o else None
    return o


def _order_live(o):
    """委托是否仍在处理中：只有部撤/已撤/已成/废单算结束。"""
    if o is None:
        return False
    status = str(getattr(o, "status", "") or "")
    return bool(status) and status not in ("5", "6", "8", "9")


def _order_filled(o):
    return abs(int(fnum(getattr(o, "filled", 0)))) if o is not None else 0


def _sell_rejects(pos):
    return int(pos.get("reject_n") or 0) if pos.get("reject_day") == today_str() else 0


def _note_sell_reject(code, pos):
    n = _sell_rejects(pos) + 1
    pos["reject_day"], pos["reject_n"] = today_str(), n
    if n == SELL_REJECT_MAX:
        log.error("[卖出] %s 卖单连续失败 %d 次，暂停盘中重试，14:45 再处理" % (code, n))


def _clear_sell_rejects(pos):
    pos.pop("reject_day", None)
    pos.pop("reject_n", None)


def _note_send_fail(context, code, pos):
    """卖单没能提交。可卖为 0 属于冻结等待，不计为被拒。"""
    if not pos:
        return False
    ea = sellable_amount(context, code)
    if ea is not None and ea <= 0:
        return False
    _note_sell_reject(code, pos)
    return True


def _chase_or_wait(code, pos, opens, snap):
    """处理在途卖单：需要时追价撤单；撤单迟迟不生效则重撤。返回台账是否变化。"""
    if pos.get("chasing") == today_str():
        waited = _minutes_since(pos.get("chase_at"))
        if waited is not None and waited < SELL_CANCEL_RETRY_MIN:
            return False
        for o in opens:
            try:
                cancel_order(o)
            except Exception as e:
                log.error("[卖出] %s 重新撤单失败：%s" % (code, e))
        pos["chase_at"] = datetime.datetime.now().strftime("%Y%m%d %H:%M")
        log.info("[卖出] %s 追价撤单后原卖单仍在，已重新撤单" % code)
        return True
    return _chase_sell(code, pos, opens, snap)


def _resend_qty(code, left, avail):
    """把半仓剩余股数整理成可申报数量；不足最小单位返回 0。"""
    q = int(left if avail is None else min(left, avail))
    raw = str(code).upper()
    bare = raw.split(".")[0][-6:]
    if bare.startswith(("688", "689")):
        return q if q >= 200 else 0
    if raw.endswith(".BJ") or bare.startswith(BJ_PREFIX):
        return q if q >= 100 else 0
    return (q // 100) * 100


def _track_half_sell(context, code, pos, snap, hm):
    """跟踪半仓卖单：被拒则允许重新半仓；挂单过久则追价。返回台账是否变化。"""
    today = today_str()
    if pos.get("half_day") != today or not pos.get("sell_oid"):
        return False
    opens = _iter_open_sell_orders(code)
    if opens is None:
        return False
    if opens:
        return _chase_or_wait(code, pos, opens, snap)
    o = _order_info(pos.get("sell_oid"))
    status = str(getattr(o, "status", "")) if o is not None else ""
    if _order_live(o):
        return False            # 委托仍在途，等下一分钟
    qty = int(fnum(pos.get("sell_qty")))
    filled = _order_filled(o)
    if o is None:
        # 查不到委托时，用持仓变化估算已成交数量
        amt = held_amount(context, code)
        base = int(fnum(pos.get("half_base")))
        if amt is None or base <= 0:
            filled = qty
        else:
            filled = max(0, base - int(amt))
    if status == "8" or filled >= qty:
        pos.pop("chasing", None)
        pos.pop("half_day", None)
        _clear_sell_rejects(pos)
        return True
    if filled > 0:
        pos["half_filled"] = True
        _clear_sell_rejects(pos)
    if pos.get("chasing") == today:
        ea = sellable_amount(context, code)
        if ea is not None and ea <= 0:
            return False
        left = _resend_qty(code, qty - filled, ea)
        if left <= 0:
            pos.pop("chasing", None)
            pos.pop("half_day", None)
            return True
        last = num(pick(snap, ("last_px", "last", "close", "price")))
        base = int(fnum(held_amount(context, code)))
        if try_sell(code, last or pos.get("entry_px"),
                    "半仓追价重挂（原因：%s）" % (pos.get("exit_reason") or "未记录"),
                    hm, context, replace=True, qty=left):
            pos.pop("chasing", None)
            _mark_sell_sent(code, pos)
            pos["half_base"] = base
            return True
        _note_sell_reject(code, pos)
        if _sell_rejects(pos) >= SELL_REJECT_MAX:
            pos.pop("chasing", None)
            pos.pop("half_day", None)
        return True
    pos.pop("half_day", None)
    if status in ("6", "9") and filled <= 0 and not pos.get("half_filled"):
        pos["half_sold"] = False
        _note_sell_reject(code, pos)
        log.info("[持仓台账] %s 半仓卖单被拒或已失效，恢复为未半仓" % code)
    return True


def check_exits(context, hm, eod=False):
    """卖出检查入口：同一时间只允许一处执行。盯盘遇到占用就跳过，定时任务等待。"""
    watch = str(hm).startswith("盯盘")
    if STATE.get("exit_busy"):
        if watch:
            return []
        end = datetime.datetime.now() + datetime.timedelta(seconds=60)
        while STATE.get("exit_busy") and datetime.datetime.now() < end:
            pass
        if STATE.get("exit_busy"):
            log.error("%s 等待上一次卖出检查超时，继续执行" % sell_tag(hm))
    STATE["exit_busy"] = True
    try:
        res = _check_exits(context, hm, eod)
        if eod:
            STATE["eod_done"] = today_str()
            try:
                g.eod_done = STATE["eod_done"]
            except Exception:
                pass
        return res
    finally:
        STATE["exit_busy"] = False
        STATE["exit_minute"] = None


def _check_exits(context, hm, eod=False):
    """每时点 / 分钟盯盘跑一次：盘中查 ②③⑥；14:45 尾盘按 ①→⑤ 全量判定。

    ⑥ 打股：回落1%半仓 / 2%清仓（盘中均须连续 EXIT_CONFIRM_BARS 分钟）、
    尾盘清剩余；ETF 盘中 ②③ 同样确认。actions 为
    (code, reason, trigger_px, sell_frac)。
    TRADE_ENABLE=False 时卖出侧只打 [卖出·模拟] 日志，不调下单 API。
    """
    sim = not TRADE_ENABLE
    tag = sell_tag(hm)

    def sinfo(msg, real_msg=None):
        # False：统一 [卖出·模拟] 前缀；True：保持原有实盘日志文案
        log.info(("%s %s" % (tag, msg)) if sim else (real_msg or msg))

    def serr(msg, real_msg=None):
        log.error(("%s %s" % (tag, msg)) if sim else (real_msg or msg))

    p = STATE.get("params") or {}
    STATE.setdefault("exit_signaled", {})
    try:
        adopt_broker_positions(context)
    except Exception as e:
        serr("收入券商持仓失败：%s" % e, "[持仓台账] 收入券商持仓失败：%s" % e)
    pos_map = STATE.setdefault("positions", {})
    if not pos_map:
        sinfo("无持仓台账，跳过", "[卖出 %s] 无持仓台账，跳过" % hm)
        return []
    if not p:
        # 参数包缺失仍要卖：打股到期 / 止盈只需快照与台账；①④⑤ 因无板块数据自然不触发
        serr("参数包未加载，仅按快照+台账判卖（①④⑤不可用）",
             "[卖出 %s] 参数包未加载，仅按快照+台账判卖（①④⑤不可用）" % hm)
    if not sim:
        reconcile_ledger(context)
        if not pos_map:
            sinfo("无持仓台账，跳过", "[卖出 %s] 无持仓台账，跳过" % hm)
            return []

    sectors = p.get("sectors") or []
    prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
    codes = []
    for pos in pos_map.values():
        codes.append(pos["code"])
        if pos.get("etf"):
            codes.append(pos["etf"])
        if eod:
            sec = find_sector(pos, sectors)
            if sec:
                codes.extend(sec["codes"])
    snaps = get_snaps(list(dict.fromkeys(codes)))

    today = today_str()
    STATE["exit_minute"] = today + " " + str(hm)[-5:]
    # 只保留当日的去重标记，避免跨日无限累积
    STATE["exit_signaled"] = {k: v for k, v in STATE["exit_signaled"].items()
                              if k.startswith(today + "|")}
    STATE["no_rebuy"] = {k: v for k, v in (STATE.get("no_rebuy") or {}).items()
                         if k.startswith(today + "|")}
    actions, dirty = [], False
    replace_codes = set()     # 撤单后重挂：替换旧委托，不受单日次数上限拦截
    items = list(pos_map.items())
    if eod:
        # 尾盘先处理股票：股票卖出不依赖 L2，先把卖单发出去
        items.sort(key=lambda kv: 0 if kv[1].get("kind") == "stock" else 1)
    flushed = 0
    need_l2 = []              # 尾盘 ①②③ 未命中的 ETF，等其余卖单发出后再拉 L2
    for code, pos in items:
        # TRADE_ENABLE 从 False→True 时，账本里可能残留模拟仓：只清台账，不下真实卖单
        if not sim and pos.get("simulated"):
            pos_map.pop(code, None)
            _after_ledger_removed(code)
            dirty = True
            log.info("[持仓台账] 移除模拟仓 %s（TRADE_ENABLE=True，不下真实卖单）" % code)
            continue
        pending = str(pos.get("exit_pending") or "")
        if pending:
            # 实盘卖单已提交：券商持仓归零才移出台账；仍持有 → 补卖 / 尾盘重判
            amt = held_amount(context, code)
            if amt is not None and amt <= 0:
                if not _pending_zero_confirmed(code):
                    continue
                pos_map.pop(code, None)
                _after_ledger_removed(code)
                dirty = True
                log.info("[持仓台账] %s 卖单已成交（券商持仓连续为 0），移除" % code)
                continue
            if amt is not None and amt > 0:
                _pending_zero_reset(code)
            if amt is None:
                # 读不到持仓接口 → 不臆测已成交，保留台账下个时点再查
                log.error("[持仓台账] !! %s 读不到券商持仓，无法确认 %s 卖单；保留台账待下个时点"
                          % (code, pending))
                continue
            if pending == today and not eod:
                # 盘中已挂卖：有在途卖单则等成交；无在途（委托被拒/已失效）则清标记重判
                opens = _iter_open_sell_orders(code)
                if opens is None:
                    continue
                chasing = pos.get("chasing") == today
                if len(opens) > 0:
                    if _chase_or_wait(code, pos, opens, snaps.get(code)):
                        dirty = True
                    continue
                o = _order_info(pos.get("sell_oid"))
                if _order_filled(o) > 0 and _sell_rejects(pos):
                    _clear_sell_rejects(pos)
                    dirty = True
                if chasing:
                    if _sell_rejects(pos) >= SELL_REJECT_MAX:
                        continue
                    ea = sellable_amount(context, code)
                    if ea is not None and ea <= 0:
                        continue        # 撤单尚未释放冻结股份
                    last = num(pick(snaps.get(code), ("last_px", "last", "close", "price")))
                    reason0 = pos.get("exit_reason") or "未记录"
                    if try_sell(code, last or pos.get("entry_px"),
                                "盘中追价重挂（原因：%s）" % reason0, hm, context, replace=True):
                        pos.pop("chasing", None)
                        _mark_sell_sent(code, pos)
                    else:
                        _note_sell_reject(code, pos)
                    dirty = True
                    continue
                status = str(getattr(o, "status", "")) if o is not None else ""
                if _order_live(o):
                    continue
                if status == "8" and fnum(pos.get("sell_qty")) >= amt:
                    continue        # 已成交，等持仓同步
                if status != "8" and _order_filled(o) <= 0:
                    _note_sell_reject(code, pos)
                pos.pop("exit_pending", None)
                pos.pop("resell_day", None)
                STATE["exit_signaled"].pop(today + "|" + code, None)
                dirty = True
                log.info("[持仓台账] %s 盘中卖单已不在途（可能被拒），清标记后重判" % code)
                # 落入下方正常判卖，用合法价差重挂
            elif pending == today and eod:
                pos.pop("chasing", None)
                # 尾盘仍持仓：卖出决定已做出，不重判（重判可能不触发而留仓）。
                # 撤单是异步的、股份仍冻结 → 撤成功则 14:50 再重挂；无单可撤则立即重挂。
                if pos.get("resell_day") == today:
                    continue
                reason0 = pos.get("exit_reason") or "未记录"
                if _cancel_open_sell_orders(code) > 0:
                    pos["resell_day"] = today
                    pos["chasing"] = today
                    pos["chase_at"] = datetime.datetime.now().strftime("%Y%m%d %H:%M")
                    dirty = True
                    log.info("[持仓台账] %s 当日卖单未成交，已撤单，撤单生效后按现价重挂（原因：%s）"
                             % (code, reason0))
                    continue
                STATE["exit_signaled"].pop(today + "|" + code, None)
                dirty = True
                b = bar_from_snap(snaps.get(code), prev_closes.get(code))
                replace_codes.add(code)
                actions.append((code, "当日卖单未成交→尾盘重挂（原因：%s）" % reason0,
                                b["c"] if b else pos.get("entry_px"), 1.0))
                continue
            else:
                # 跨日仍持有 → 补卖
                pos.pop("chasing", None)
                if not eod and _sell_rejects(pos) >= SELL_REJECT_MAX:
                    continue
                b = bar_from_snap(snaps.get(code), prev_closes.get(code))
                if pos.get("kind") == "stock":
                    if not b and not eod:
                        continue    # 行情未就绪，等下一分钟再判断是否触及涨停
                    up = stock_limitup_hold(pos, b)
                    if up:
                        if eod or pos.get("hold_log_day") != today:
                            pos["hold_log_day"] = today
                            log.info("[卖出 %s] %s 当日触及涨停 %.3f，现价 %.3f 回落不足 %.0f%%，暂缓补卖"
                                     % (hm, code, up, b["c"], STOCK_LIMITUP_DROP_PCT))
                        continue
                actions.append((code, "%s 卖单未成交→补卖（原因：%s）"
                                % (pending, pos.get("exit_reason") or "未记录"),
                                b["c"] if b else pos.get("entry_px"), 1.0))
                continue
        if STATE["exit_signaled"].get(today + "|" + code):
            continue
        if not sim and code in (STATE.get("zero_seen") or {}):
            continue            # 券商持仓暂为 0，等待对账确认
        if not sim and not eod:
            if pos.get("half_sold") and _track_half_sell(context, code, pos, snaps.get(code), hm):
                dirty = True
            if pos.get("chasing") == today or _sell_rejects(pos) >= SELL_REJECT_MAX:
                continue
        if pos.get("adopted") and str(pos.get("open_date")) == today:
            # 手工当日买入：T+1 今天卖不了，明天起按策略判卖
            continue
        # 融合：结构接回当日不再卖出（含打股到期强平）
        if pos.get("post_rebuy_grace"):
            if str(pos.get("rebuy_day") or "") == today:
                continue
            pos["post_rebuy_grace"] = False
            dirty = True
        days = held_trade_days(pos.get("open_date"), p)
        if pos.get("kind") == "stock":
            b = bar_from_snap(snaps.get(code), prev_closes.get(code))
            # 只在 exit_date（开仓次日）执行；回落1%半仓 / 2%清仓 / 尾盘必清剩余
            due = str(pos.get("exit_date") or "") or None
            if due:
                due_now, overdue = (due <= today), (due < today)
            else:
                due_now = (days is not None and days >= 1)
                overdue = (days is not None and days > 1)
            cf0 = (pos.get("exit_confirm_kind"), int(pos.get("exit_confirm_bars") or 0))
            hit = eval_stock_exit(pos, b, 1 if due_now else 0, eod)
            cf1 = (pos.get("exit_confirm_kind"), int(pos.get("exit_confirm_bars") or 0))
            if cf1 != cf0:
                dirty = True
                if (not eod) and cf1[1] > 0 and not hit:
                    sinfo("%s 盘中卖出确认中 %s %d/%d"
                          % (code, cf1[0] or "", cf1[1], EXIT_CONFIRM_BARS),
                          "[卖出 %s] %s 盘中卖出确认中 %s %d/%d"
                          % (hm, code, cf1[0] or "", cf1[1], EXIT_CONFIRM_BARS))
            if hit:
                frac = hit[2] if len(hit) > 2 else 1.0
                actions.append((code, hit[0], hit[1], frac))
            elif eod and due_now:
                # eval 因涨停返回 None 时绝不能走兜底，否则等于无视涨停强平
                if b and is_limit_up(b.get("pc"), b.get("c"), b.get("h"), code,
                                     pos.get("name") or "", b.get("up_px")):
                    log.info("[卖出 %s] %s 尾盘涨停，跳过强制清仓，留待非涨停日"
                             % (hm, code))
                elif stock_limitup_hold(pos, b):
                    up = stock_limitup_hold(pos, b)
                    log.info("[卖出 %s] %s 当日触及涨停 %.3f，现价 %.3f 仅回落 %.2f%%"
                             "（需 ≥%.0f%%），跳过清仓，留待下一交易日"
                             % (hm, code, up, b["c"], (1 - b["c"] / up) * 100,
                                STOCK_LIMITUP_DROP_PCT))
                else:
                    last = num(pick(snaps.get(code), ("last_px", "last", "close", "price")))
                    actions.append((code, "打股超期兜底清仓" if overdue
                                    else "打股到期兜底清仓（行情缺失）",
                                    (b["c"] if b else None) or last or pos.get("entry_px"),
                                    1.0))
            continue

        sec = find_sector(pos, sectors)
        if sec and not (pos.get("name") or pos.get("sector")):
            pos["name"] = sec["name"]
            pos["sector"] = sec["name"]
            dirty = True
        if str(pos.get("open_date")) == today:
            # 当天买的 ETF（BUY_TIME 早于尾盘时会出现）：T+1 今天卖不了，明天起判卖
            continue
        eb = etf_bar(pos.get("etf") or code, snaps, p)
        b = eb or bar_from_snap(snaps.get(code), prev_closes.get(code))
        # 盘中判 ②(次日回落2%) + ③(+10%止盈)；①④⑤ 仍尾盘
        if eod:
            bo = sector_ohlc_ew(sec, snaps, prev_closes) if sec else None
            sb = sector_bar(sec, snaps, prev_closes) if sec else None
            # ①②③ 只看行情，先判；命中立即卖，未命中再拉 L2 判 ④⑤
            hit = eval_etf_exit(pos, sb, eb, b, None, None, days, True, bo)
            if hit:
                actions.append((code, hit[0], hit[1], 1.0))
                if RE_ENTRY_TAG in hit[0] and sec:
                    STATE["no_rebuy"][today + "|" + sec["name"]] = True
            else:
                need_l2.append((code, pos, sec, sb, eb, b, days, bo))
            continue
        cf0 = (pos.get("exit_confirm_kind"), int(pos.get("exit_confirm_bars") or 0))
        hit = eval_etf_exit(pos, None, eb, b, None, None, days, eod)
        cf1 = (pos.get("exit_confirm_kind"), int(pos.get("exit_confirm_bars") or 0))
        if cf1 != cf0:
            dirty = True
        if (not eod) and cf1 != cf0 and cf1[1] > 0 and not hit:
            sinfo("%s 盘中卖出确认中 %s %d/%d"
                  % (code, cf1[0] or "", cf1[1], EXIT_CONFIRM_BARS),
                  "[卖出 %s] %s 盘中卖出确认中 %s %d/%d"
                  % (hm, code, cf1[0] or "", cf1[1], EXIT_CONFIRM_BARS))
        if hit:
            actions.append((code, hit[0], hit[1], 1.0))
    STATE["exit_minute"] = None
    if dirty:
        save_ledger()
        dirty = False
    if need_l2:
        if actions:
            _send_exits(context, hm, eod, actions, replace_codes, pos_map, today, sim, sinfo)
            flushed = len(actions)
        for code, pos, sec, sb, eb, b, days, bo in need_l2:
            fund, _src = sector_fund(sec, snaps, p) if sec else (None, "none")
            in_sig = in_buy_signal(sec, snaps, p, prev_closes, bo)
            before = (pos.get("buy_entries"), pos.get("in_buy_signal"))
            hit = eval_etf_exit(pos, sb, eb, b, fund, in_sig, days, True, bo)
            if (pos.get("buy_entries"), pos.get("in_buy_signal")) != before:
                dirty = True
            if hit:
                actions.append((code, hit[0], hit[1], 1.0))
                if RE_ENTRY_TAG in hit[0] and sec:
                    STATE["no_rebuy"][today + "|" + sec["name"]] = True
        if dirty:
            save_ledger()

    _send_exits(context, hm, eod, actions[flushed:], replace_codes, pos_map, today, sim, sinfo)
    joined = "；".join("%s→%s" % (c, r) for c, r, _p, _f in actions)
    if actions:
        sinfo("触发 %d 笔：%s" % (len(actions), joined),
              "[卖出 %s] 触发 %d 笔：%s" % (hm, len(actions), joined))
    elif not str(hm).startswith("盯盘"):
        # 分钟盯盘无信号不打日志，否则持仓日每分钟刷一行
        sinfo("无卖出信号", "[卖出 %s] 无卖出信号" % hm)
    return actions


def _send_exits(context, hm, eod, actions, replace_codes, pos_map, today, sim, sinfo):
    for code, reason, trigger_px, sell_frac in actions:
        key = today + "|" + code
        if STATE["exit_signaled"].get(key):
            continue
        pos0 = pos_map.get(code) or {}
        if sell_frac < 1.0 and pos0.get("half_sold"):
            continue
        if sell_frac < 1.0 and not sim:
            amt_now = held_amount(context, code)
            if amt_now is not None and partial_sell_qty(code, amt_now, sell_frac) <= 0:
                sell_frac = 1.0
                reason = reason + "（持仓不足以拆半→整笔清）"
        if eod and not sim and sell_frac >= 1.0 and pos0.get("half_sold") \
                and _cancel_open_sell_orders(code) > 0:
            # 半仓单尾盘仍未成交：撤掉，14:50 释放冻结后整笔重挂
            pos0["exit_reason"] = reason
            pos0["exit_pending"] = today
            pos0["resell_day"] = today
            pos0["chasing"] = today
            pos0["chase_at"] = datetime.datetime.now().strftime("%Y%m%d %H:%M")
            pos0["eod_unsent"] = today
            STATE["exit_signaled"][key] = True
            log.info("[持仓台账] %s 半仓单未成交已撤，撤单生效后整笔重挂（原因：%s）" % (code, reason))
            save_ledger()
            continue
        base = int(fnum(held_amount(context, code))) if sell_frac < 1.0 and not sim else 0
        if not try_sell(code, trigger_px, reason, hm, context,
                        replace=(code in replace_codes), sell_frac=sell_frac):
            if not sim and not eod and _note_send_fail(context, code, pos_map.get(code)):
                save_ledger()
            elif not sim and eod and code in pos_map:
                amt_left = held_amount(context, code)
                if amt_left is None or amt_left > 0:
                    # 保留卖出决定，交给尾盘跟进；当天仍卖不掉则下一交易日补卖
                    if not pos0.get("exit_pending"):
                        pos0["exit_reason"] = reason
                    pos0["exit_pending"] = today
                    pos0["eod_unsent"] = today
                    STATE["exit_signaled"][key] = True
                    log.error("[持仓台账] %s 尾盘卖单未提交成功，保留待卖标记，稍后重试" % code)
                    save_ledger()
            continue
        if sell_frac < 1.0:
            # 半仓：台账保留，标 half_sold，等回落2%或尾盘清剩余
            pos = pos_map.get(code)
            if pos is not None:
                pos["half_sold"] = True
                if not sim:
                    _mark_sell_sent(code, pos)
                    pos["half_day"], pos["half_base"] = today, base
                    pos.pop("half_filled", None)
                    pos.pop("chasing", None)
                pos["exit_confirm_kind"] = ""
                pos["exit_confirm_bars"] = 0
                pos["exit_reason"] = reason
            sinfo("半仓已处理 %s，台账保留等回落2%%/尾盘" % code,
                  "[持仓台账] %s 半仓委托已提交，台账保留等回落2%%或尾盘清剩余" % code)
            save_ledger()
            continue
        STATE["exit_signaled"][key] = True
        if sim:
            pos_map.pop(code, None)
            _after_ledger_removed(code)
            sinfo("已移除台账 %s（模拟卖出，信号闭环）" % code)
        else:
            pos = pos_map.get(code)
            if pos is not None:
                if not pos.get("exit_pending"):
                    pos["exit_reason"] = reason
                pos["exit_pending"] = today
                pos.pop("half_day", None)
                pos.pop("chasing", None)
                pos.pop("eod_unsent", None)
                _mark_sell_sent(code, pos)
            log.info("[持仓台账] %s 清仓委托已提交，券商持仓归零后移除" % code)
        save_ledger()
    save_intraday_state()


# ═══════════════════════════════════════════════════════════════════════════
# Ptrade 生命周期
# ═══════════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════════
# 接回观察（板块梯队 / 15 分钟窗 / 卖出后跟踪；默认只记录不下单）
# ═══════════════════════════════════════════════════════════════════════════

def _obs_sector_for_code(code, etf=None):
    nm = _sector_name_for_code(code, etf)
    return nm or (STATE.get("positions") or {}).get(code, {}).get("sector") or \
        (STATE.get("positions") or {}).get(code, {}).get("name")


def _obs_trade_dates():
    p = STATE.get("params") or {}
    return [str(x).replace("-", "")[:8] for x in (p.get("trade_dates") or []) if x]


def _obs_close_limit_up(pc, close_px, code, name=""):
    """历史连板：仅收盘价封涨停（不用最高价触及）。"""
    if not pc or not close_px:
        return False
    return is_limit_up(pc, close_px, close_px, code, name)


def _obs_lianban_height(code, name=""):
    """连板高度：历史按收盘涨停累计；当日仅当现价仍涨停时 +1（炸板未回封不计当日）。"""
    p = STATE.get("params") or {}
    pc_map = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
    rows = hist_rows_adj(code, OBS_LIANBAN_LOOKBACK + 2, ("close",))
    if not rows:
        h_hist = 0
    else:
        day = today_str()
        end = len(rows) - 1
        if end >= 0:
            rd = str(rows[end].get("_dt", "")).replace("-", "")[:8]
            if rd == day or (not rd and end == len(rows) - 1):
                end -= 1
        h_hist = 0
        for i in range(end, -1, -1):
            r = rows[i]
            pc = fnum(rows[i - 1].get("close")) if i > 0 else pc_map.get(code)
            if _obs_close_limit_up(pc, r.get("close"), code, name):
                h_hist += 1
            else:
                break
    snaps = get_snaps([code])
    b = bar_from_snap(snaps.get(code), pc_map.get(code))
    if b and is_limit_up(b.get("pc"), b["c"], b["c"], code, name, b.get("up_px")):
        return h_hist + 1
    return h_hist


def _obs_sector_limit_heights(sec, snaps, prev_closes, stocks_meta):
    """板块内涨停股连板高度列表（降序）。"""
    hs = []
    for code in (sec.get("codes") or []):
        s = snaps.get(code)
        b = bar_from_snap(s, prev_closes.get(code))
        if not b:
            continue
        nm = (stocks_meta.get(code) or {}).get("name") or ""
        if not is_limit_up(b.get("pc"), b["c"], b["c"], code, nm, b.get("up_px")):
            continue
        hs.append(_obs_lianban_height(code, nm))
    hs.sort(reverse=True)
    return hs


def _obs_session_alive(sess):
    if not sess:
        return False
    if sess.get("phase") == "holding":
        return True
    try:
        return int(sess.get("days_left")) >= 0
    except Exception:
        return False


def _obs_find_session(code):
    for sess in STATE.get("obs_sessions") or []:
        if sess.get("code") == code and _obs_session_alive(sess):
            return sess
    return None


def _obs_copy_buy_refs(sess, code):
    """会话参照跟买入日梯队对齐；买入日收盘前可以还没有梯队。"""
    if not sess or not code:
        return
    meta = (STATE.get("obs_holdings") or {}).get(code) or {}
    saved = (STATE.get("obs_saved_refs") or {}).get(code) or {}
    src = meta if meta.get("limit_snap") or meta.get("max_h") is not None else saved
    if not src:
        src = meta or saved
    if src.get("max_h") is not None:
        sess["ref_max_h"] = src.get("max_h")
    if src.get("second_h") is not None:
        sess["ref_second_h"] = src.get("second_h")
    if src.get("limit_snap"):
        sess["ref_stock_heights"] = dict(src.get("limit_snap") or {})
    if src.get("sector") and not sess.get("sector"):
        sess["sector"] = src.get("sector")
    if src.get("buy_date"):
        sess["buy_date"] = src.get("buy_date")


def obs_register_holding(code, sector=None, manual=False):
    if not code:
        return
    sector = sector or _obs_sector_for_code(code)
    if not sector:
        log.info("[接回观察] %s 板块映射失败，观察未启动" % code)
        return
    prev = (STATE.get("obs_holdings") or {}).get(code) or {}
    pos = (STATE.get("positions") or {}).get(code) or {}
    ledger_day = str(pos.get("open_date") or "")
    # 已有观察买入日优先；否则用台账开仓日，避免隔夜纳入/重启补登记写成今天
    day = prev.get("buy_date") or (ledger_day if ledger_day else today_str())
    STATE.setdefault("obs_holdings", {})[code] = {
        "code": code, "sector": sector, "buy_date": day,
        "max_h": prev.get("max_h"), "second_h": prev.get("second_h"),
        "height_tag": prev.get("height_tag") or "",
        "limit_snap": dict(prev.get("limit_snap") or {}),
        "manual": bool(manual),
    }
    if not prev.get("limit_snap"):
        STATE["obs_holdings"][code].pop("limit_snap", None)
    log.info("[接回观察] 纳入持仓 sector=%s code=%s 买入日=%s%s"
             % (sector, code, day, "·手工" if manual else ""))
    try:
        obs_start_holding_session(code, sector)
    except Exception as e:
        log.info("[接回观察] 买入后启动观察失败：%s" % e)
    save_obs_state()
    _obs_replay_slot_if_needed()


def obs_release_holding(code):
    """台账已不再持有该代码时，移出观察持仓，并留下买入日梯队供接回恢复。"""
    if not code:
        return
    meta = (STATE.get("obs_holdings") or {}).pop(code, None)
    if meta:
        saved_prev = (STATE.get("obs_saved_refs") or {}).get(code) or {}
        snap = dict(meta.get("limit_snap") or {})
        max_h = meta.get("max_h")
        second_h = meta.get("second_h")
        if (not snap) and saved_prev.get("limit_snap") \
                and str(saved_prev.get("buy_date") or "") == str(meta.get("buy_date") or ""):
            snap = dict(saved_prev.get("limit_snap") or {})
            if max_h is None:
                max_h = saved_prev.get("max_h")
            if second_h is None:
                second_h = saved_prev.get("second_h")
        STATE.setdefault("obs_saved_refs", {})[code] = {
            "buy_date": meta.get("buy_date"),
            "sector": meta.get("sector"),
            "max_h": max_h,
            "second_h": second_h,
            "limit_snap": snap,
        }
        log.info("[接回观察] 移出观察持仓 code=%s 买入日=%s" % (code, meta.get("buy_date") or "无"))
    try:
        obs_continue_after_sell(code, sector=(meta or {}).get("sector") if meta else None,
                                sell_reason="")
    except Exception as e:
        log.info("[接回观察] 清仓后继续观察失败：%s" % e)
    save_obs_state()


def obs_restore_after_rebuy(code, open_date=None):
    """接回后观察买入日和买入日梯队保持原买入日，不改成接回当天。

    台账里 ETF 开仓日可以改成接回日，观察不跟这个改动。
    """
    if not code:
        return
    meta = (STATE.get("obs_holdings") or {}).get(code)
    if not meta:
        return
    saved = (STATE.get("obs_saved_refs") or {}).get(code) or {}
    if saved.get("buy_date"):
        meta["buy_date"] = saved.get("buy_date")
    elif open_date:
        meta["buy_date"] = str(open_date)
    if saved.get("max_h") is not None:
        meta["max_h"] = saved.get("max_h")
    if saved.get("second_h") is not None:
        meta["second_h"] = saved.get("second_h")
    if saved.get("limit_snap"):
        meta["limit_snap"] = dict(saved.get("limit_snap") or {})
    if saved.get("sector") and not meta.get("sector"):
        meta["sector"] = saved.get("sector")
    sess = _obs_find_session(code)
    if sess:
        sess["phase"] = "holding"
        sess["days_left"] = None
        sess["sell_date"] = ""
        sess["pending_sell_reason"] = ""
        _obs_copy_buy_refs(sess, code)
        log.info("[接回观察] 接回后继续持仓观察 code=%s 买入日=%s"
                 % (code, meta.get("buy_date") or "无"))
    log.info("[接回观察] 接回后观察持仓 %s 买入日=%s 买入日最高板=%s 次高板=%s 参照涨停%d只"
             % (code, meta.get("buy_date") or "无",
                meta.get("max_h") if meta.get("max_h") is not None else "无",
                meta.get("second_h") if meta.get("second_h") is not None else "无",
                len(meta.get("limit_snap") or {})))
    save_obs_state()


def _obs_sync_from_ledger():
    """启动后：台账有仓就保证观察从持仓开始；台账已空的持仓观察转入卖出后跟踪。"""
    positions = STATE.get("positions") or {}
    for code, pos in list(positions.items()):
        if code in (STATE.get("obs_holdings") or {}):
            sess = _obs_find_session(code)
            if not sess:
                obs_start_holding_session(code, pos.get("sector") or pos.get("name"))
            elif sess.get("phase") != "holding":
                # 台账仍持有时，会话必须回到持仓，即使落盘状态写成了卖出后
                sess["phase"] = "holding"
                sess["days_left"] = None
                sess["sell_date"] = ""
                sess["pending_sell_reason"] = ""
                _obs_copy_buy_refs(sess, code)
                log.info("[接回观察] 台账仍持有 %s，会话改回持仓观察" % code)
            continue
        obs_register_holding(code, sector=pos.get("sector") or pos.get("name"), manual=True)
    for code in list(STATE.get("obs_holdings") or {}):
        if code not in positions:
            obs_release_holding(code)
    save_obs_state()


def _refresh_day_bought():
    """有持仓，或当天已经新开过仓，才视为今日不可再开。隔夜仓卖掉后允许再判买入。"""
    STATE["day_bought"] = bool(STATE.get("positions")) or bool(STATE.get("bought_today"))


def obs_drop_unfilled(code):
    """未成交买单移出台账：丢掉观察会话，不转入卖出后 3 日观察。"""
    if not code:
        return
    (STATE.get("obs_holdings") or {}).pop(code, None)
    STATE["obs_sessions"] = [s for s in (STATE.get("obs_sessions") or [])
                             if s.get("code") != code]
    log.info("[接回观察] %s 买单未成交，观察会话已丢弃，不转入卖出后观察" % code)
    save_obs_state()


def _after_ledger_removed(code, unfilled=False):
    try:
        if unfilled:
            obs_drop_unfilled(code)
        else:
            obs_release_holding(code)
    except Exception as e:
        log.info("[接回观察] 移出观察持仓失败：%s" % e)
    _refresh_day_bought()


def _obs_replay_slot_if_needed():
    """本档 15 分钟窗已经打过时，后登记的持仓要补打这一窗。"""
    slot = STATE.get("obs_last_slot")
    if not slot:
        return
    STATE["obs_last_slot"] = None
    try:
        obs_tick_15m(None, slot, force=True)
    except Exception as e:
        log.info("[接回观察] 补打本档观察窗失败：%s" % e)


def obs_close_buy_day_heights():
    """买入日收盘：登记板块最高板、次高板。"""
    day = today_str()
    if STATE.get("obs_height_close_done") == day:
        return
    p = STATE.get("params") or {}
    sectors = {s["name"]: s for s in (p.get("sectors") or [])}
    prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
    stocks_meta = p.get("stocks") or {}
    codes = list(STATE.get("obs_holdings") or {})
    if not codes:
        return
    all_codes = list(codes)
    for sec in sectors.values():
        all_codes.extend(sec.get("codes") or [])
    snaps = get_snaps(list(dict.fromkeys(all_codes)))
    logged_sectors = set()
    for code, meta in list((STATE.get("obs_holdings") or {}).items()):
        if str(meta.get("buy_date")) != day:
            continue
        sec = sectors.get(meta.get("sector"))
        if not sec:
            continue
        hs = _obs_sector_limit_heights(sec, snaps, prev_closes, stocks_meta)
        mh = hs[0] if hs else 0
        sh = hs[1] if len(hs) > 1 else 0
        snap = _obs_sector_limit_stock_map(sec, snaps, prev_closes, stocks_meta)
        meta["max_h"] = mh
        meta["second_h"] = sh
        meta["limit_snap"] = snap
        sess = _obs_find_session(code)
        if sess:
            sess["ref_max_h"] = mh
            sess["ref_second_h"] = sh
            sess["ref_stock_heights"] = dict(snap)
            sess["buy_date"] = meta.get("buy_date")
        log.info("[接回观察] 买入日收盘梯队 %s 最高板=%d 次高板=%d 涨停股%d只"
                 % (meta.get("sector"), mh, sh, len(snap)))
        sec_name = meta.get("sector")
        if sec_name not in logged_sectors:
            logged_sectors.add(sec_name)
            try:
                _obs_log_limit_stock_rows(
                    "买入日收盘", sec_name, snap, snaps, prev_closes, stocks_meta)
            except Exception as e:
                log.info("[接回观察] 买入日涨停明细打印失败：%s" % e)
    STATE["obs_height_close_done"] = day
    save_obs_state()


def _obs_sector_limit_stock_map(sec, snaps, prev_closes, stocks_meta):
    """板块内现价仍涨停的个股 → {code: 连板高度}。"""
    out = {}
    for code in (sec.get("codes") or []):
        s = snaps.get(code)
        b = bar_from_snap(s, prev_closes.get(code))
        if not b:
            continue
        nm = (stocks_meta.get(code) or {}).get("name") or ""
        if not is_limit_up(b.get("pc"), b["c"], b["c"], code, nm, b.get("up_px")):
            continue
        out[code] = _obs_lianban_height(code, nm)
    return out


def _obs_eval_height_tag(sess, sec, snaps, prev_closes, stocks_meta):
    """买入日个股高度快照为参照：现价仍涨停且今日高度≥参照+1，视为仍在晋级（可连板累加）。"""
    ref_map = sess.get("ref_stock_heights") or {}
    ref_max = int(sess.get("ref_max_h") or 0)
    ref_second = int(sess.get("ref_second_h") or 0)
    cur_hs = _obs_sector_limit_heights(sec, snaps, prev_closes, stocks_meta)
    cur_max = cur_hs[0] if cur_hs else 0

    promotions = []
    for code, rh in ref_map.items():
        rh = int(rh)
        s = snaps.get(code)
        b = bar_from_snap(s, prev_closes.get(code))
        if not b:
            continue
        nm = (stocks_meta.get(code) or {}).get("name") or ""
        if not is_limit_up(b.get("pc"), b["c"], b["c"], code, nm, b.get("up_px")):
            continue
        ch = _obs_lianban_height(code, nm)
        if ch >= rh + 1:
            promotions.append((code, rh, ch))

    if promotions:
        if ref_max > 0 and cur_max < ref_max:
            tag = "高度降一档·仍有晋级"
        elif ref_max > 0 and any(rh == ref_max for _, rh, _ in promotions):
            tag = "高度维持·原最高板个股晋级"
        elif ref_second > 0 and any(rh == ref_second for _, rh, _ in promotions):
            tag = "高度维持·次高板个股晋级"
        elif ref_second > 0 and any(rh < ref_second for _, rh, _ in promotions):
            tag = "高度维持·更低一档个股晋级"
        else:
            tag = "高度维持·个股晋级"
        return tag, promotions

    if ref_max > 0 and cur_max >= ref_max:
        return "高度维持", []
    if not cur_hs:
        return "高度断档", []
    return "高度走弱", []


def _obs_height_alive_for_rebuy(tag):
    """★成立须个股晋级；原高度在但无 +1、走弱、断档均不算。"""
    return tag is not None and "晋级" in tag


def _obs_new_session(code, sector, phase, sell_reason=""):
    meta = (STATE.get("obs_holdings") or {}).get(code) or {}
    saved = (STATE.get("obs_saved_refs") or {}).get(code) or {}
    if not meta and saved:
        meta = saved
    sector = sector or meta.get("sector") or _obs_sector_for_code(code)
    if not sector:
        return None
    ref_snap = dict(meta.get("limit_snap") or {})
    if not ref_snap and saved.get("limit_snap"):
        ref_snap = dict(saved.get("limit_snap") or {})
    if not ref_snap:
        p = STATE.get("params") or {}
        sec_obj = next((s for s in (p.get("sectors") or []) if s.get("name") == sector), None)
        if sec_obj:
            prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
            stocks_meta = p.get("stocks") or {}
            snaps = get_snaps(list(sec_obj.get("codes") or []))
            ref_snap = _obs_sector_limit_stock_map(sec_obj, snaps, prev_closes, stocks_meta)
    ref_max_h = meta.get("max_h")
    ref_second_h = meta.get("second_h")
    if ref_max_h is None and saved.get("max_h") is not None:
        ref_max_h = saved.get("max_h")
    if ref_second_h is None and saved.get("second_h") is not None:
        ref_second_h = saved.get("second_h")
    holding = phase == "holding"
    sess = {
        "code": code, "sector": sector,
        "phase": "holding" if holding else "post_sell",
        "buy_date": meta.get("buy_date") or saved.get("buy_date") or today_str(),
        "sell_date": "" if holding else today_str(),
        "sell_reason": "" if holding else (sell_reason or ""),
        "pending_sell_reason": "",
        "ref_max_h": ref_max_h, "ref_second_h": ref_second_h,
        "ref_stock_heights": ref_snap,
        "days_left": None if holding else OBS_POST_SELL_DAYS,
        "ladder_cum": [],
        "obs_start_code_ret": None, "obs_start_sector_ret": None,
        "low_code_pct": None, "low_sector_ret": None,
        "low_seen": False,
        "price_recovered": False,
        "recover_code_pct": None, "recover_sector_ret": None,
        "in_pullback": False,
        "l2_cum_anchor": None,
        "l2_anchor_set": False,
        "prev_window_net": None,
        "flip_stage": 0,
        "flip_first_win": None,
        "rebuy_logged": False,
        "hold_establish_logged": False,
        "height_tag": "",
        "windows": [],
    }
    kept = [s for s in (STATE.get("obs_sessions") or []) if s.get("code") != code]
    kept.append(sess)
    STATE["obs_sessions"] = kept
    return sess


def obs_start_holding_session(code, sector=None):
    """买入或手工纳入后立刻开始跟踪，持仓期间不按卖出观察日倒计时。"""
    if not code:
        return
    existing = _obs_find_session(code)
    if existing:
        existing["phase"] = "holding"
        existing["days_left"] = None
        existing["sell_date"] = ""
        if sector and not existing.get("sector"):
            existing["sector"] = sector
        _obs_copy_buy_refs(existing, code)
        return
    sess = _obs_new_session(code, sector, "holding")
    if not sess:
        return
    log.info("[接回观察] 买入启动跟踪 code=%s sector=%s 买入日=%s"
             % (code, sess.get("sector"), sess.get("buy_date") or "无"))
    try:
        _obs_log_session_ref(sess)
    except Exception as e:
        log.info("[接回观察] 买入参照梯队打印失败：%s" % e)
    save_obs_state()


def obs_continue_after_sell(code, sector=None, sell_reason=""):
    """清仓后沿用买入时开的会话，转入卖出后再观察 N 个交易日。

    实盘卖单已报、台账还在时，继续按持仓观察，等确认清仓后再开始卖出后倒计时。
    """
    if not code:
        return
    still_held = code in (STATE.get("obs_holdings") or {}) or code in (STATE.get("positions") or {})
    existing = _obs_find_session(code)
    if still_held:
        if existing and sell_reason:
            existing["pending_sell_reason"] = sell_reason
        return
    today = today_str()
    if existing and existing.get("phase") == "post_sell" \
            and str(existing.get("sell_date") or "") == today:
        if sell_reason:
            existing["sell_reason"] = sell_reason
        _obs_copy_buy_refs(existing, code)
        save_obs_state()
        return
    if existing:
        existing["phase"] = "post_sell"
        existing["sell_date"] = today
        existing["sell_reason"] = sell_reason or existing.get("pending_sell_reason") or existing.get("sell_reason") or ""
        existing["pending_sell_reason"] = ""
        existing["days_left"] = OBS_POST_SELL_DAYS
        existing["rebuy_logged"] = False
        _obs_copy_buy_refs(existing, code)
        log.info("[接回观察] 卖出后继续跟踪 code=%s sector=%s 再观察%d个交易日"
                 % (code, existing.get("sector"), OBS_POST_SELL_DAYS))
        try:
            _obs_log_session_ref(existing)
        except Exception as e:
            log.info("[接回观察] 卖出参照梯队打印失败：%s" % e)
        save_obs_state()
        return
    sess = _obs_new_session(code, sector, "post_sell", sell_reason=sell_reason)
    if not sess:
        return
    log.info("[接回观察] 卖出启动跟踪 code=%s sector=%s 再观察%d个交易日"
             % (code, sess.get("sector"), OBS_POST_SELL_DAYS))
    try:
        _obs_log_session_ref(sess)
    except Exception as e:
        log.info("[接回观察] 卖出参照梯队打印失败：%s" % e)
    save_obs_state()


def obs_start_session(code, sector, sell_reason=""):
    """兼容旧调用：清仓后继续观察。买入启动走 obs_start_holding_session。"""
    obs_continue_after_sell(code, sector=sector, sell_reason=sell_reason)


def _obs_sector_bar_ret(sec, snaps, prev_closes):
    sb = sector_bar(sec, snaps, prev_closes)
    return sb["ret"] if sb else None


def _obs_sector_l2_cum(sec, snaps, params):
    """板块成分股当日 L2 大单买/卖累计（元）。"""
    total_buy = total_sell = 0.0
    any_ok = False
    for code in (sec.get("codes") or []):
        f = aggregate_l2_fund(code)
        if f is None:
            continue
        any_ok = True
        total_buy += fnum(f.get("buy"))
        total_sell += fnum(f.get("sell"))
    if not any_ok:
        return None
    return {"buy": total_buy, "sell": total_sell}


def _obs_window_sector_big_net(sec, sess, snaps, params):
    """15 分钟窗增量：本窗大单买、卖、净额（相对上一观察窗末的累计）。"""
    cum = _obs_sector_l2_cum(sec, snaps, params)
    if cum is None:
        return None
    if not sess.get("l2_anchor_set"):
        sess["l2_cum_anchor"] = dict(cum)
        sess["l2_anchor_set"] = True
        return {"buy": 0.0, "sell": 0.0, "net": 0.0, "anchor_only": True}
    prev = sess.get("l2_cum_anchor") or {"buy": 0.0, "sell": 0.0}
    win = {
        "buy": cum["buy"] - fnum(prev.get("buy")),
        "sell": cum["sell"] - fnum(prev.get("sell")),
    }
    win["net"] = win["buy"] - win["sell"]
    win["anchor_only"] = False
    sess["l2_cum_anchor"] = dict(cum)
    return win


def _obs_code_ret(code, snaps, prev_closes):
    b = bar_from_snap(snaps.get(code), prev_closes.get(code))
    return b["ret"] if b else None


def _obs_stock_name(code, stocks_meta):
    return ((stocks_meta or {}).get(code) or {}).get("name") or ""


def _obs_stock_label(code, stocks_meta):
    nm = _obs_stock_name(code, stocks_meta)
    return ("%s %s" % (code, nm)) if nm else str(code)


def _obs_fmt_pct(x):
    if x is None:
        return "无"
    return "%+.2f%%" % fnum(x)


def _obs_fmt_pp_delta(cur, prev):
    if cur is None or prev is None:
        return "无"
    return "%+.2f个百分点" % (fnum(cur) - fnum(prev))


def _obs_fmt_amt(yuan):
    """大单金额（元）打成带符号的万/亿。"""
    v = fnum(yuan)
    av = abs(v)
    if av >= 1e8:
        txt = "%.2f亿" % (av / 1e8)
    else:
        txt = "%.1f万" % (av / 1e4)
    if v > 0:
        return "+" + txt
    if v < 0:
        return "-" + txt
    return txt


def _obs_fmt_int_delta(cur, prev):
    if prev is None:
        return "无"
    d = int(cur) - int(prev)
    return "%+d" % d


def _obs_limit_touch_px(pc, code, name, up_px):
    up = fnum(up_px)
    if pc and up > pc and up < pc * 2:
        return up * 0.998
    if not pc:
        return None
    return pc * (1 + limit_up_pct(code, name) / 100.0) * 0.998


def _obs_bar_touched_limit(b, code, name):
    if not b:
        return False
    thr = _obs_limit_touch_px(b.get("pc"), code, name, b.get("up_px"))
    if not thr:
        return False
    hi = b.get("h")
    return hi is not None and fnum(hi) >= thr


def _obs_sector_quote_breadth(sec, snaps, prev_closes, stocks_meta):
    """成分股行情覆盖、涨跌家数，以及最高触及涨停但现价未封的名单。"""
    codes = list(sec.get("codes") or [])
    up = down = flat = missing = 0
    opened = []
    for code in codes:
        b = bar_from_snap(snaps.get(code), prev_closes.get(code))
        if not b:
            missing += 1
            continue
        ret = fnum(b.get("ret"))
        if ret > 1e-9:
            up += 1
        elif ret < -1e-9:
            down += 1
        else:
            flat += 1
        nm = _obs_stock_name(code, stocks_meta)
        sealed = is_limit_up(b.get("pc"), b["c"], b["c"], code, nm, b.get("up_px"))
        if (not sealed) and _obs_bar_touched_limit(b, code, nm):
            opened.append((code, nm, b.get("ret"), b.get("c"), b.get("h")))
    opened.sort(key=lambda x: (-fnum(x[2]), x[0]))
    return {
        "members": len(codes), "quoted": len(codes) - missing, "missing": missing,
        "up": up, "down": down, "flat": flat, "opened": opened,
    }


def _obs_limit_rows(limit_map, snaps, prev_closes, stocks_meta):
    rows = []
    for code, height in (limit_map or {}).items():
        b = bar_from_snap(snaps.get(code), prev_closes.get(code))
        rows.append({
            "code": code,
            "name": _obs_stock_name(code, stocks_meta),
            "height": int(height or 0),
            "ret": None if not b else b.get("ret"),
            "px": None if not b else b.get("c"),
            "high": None if not b else b.get("h"),
            "up_px": None if not b else b.get("up_px"),
            "pc": None if not b else b.get("pc"),
        })
    rows.sort(key=lambda r: (-r["height"], r["code"]))
    return rows


def _obs_log_limit_stock_rows(tag, sector, limit_map, snaps, prev_closes, stocks_meta,
                              prev_map=None):
    rows = _obs_limit_rows(limit_map, snaps, prev_closes, stocks_meta)
    if not rows:
        log.info("[接回观察] %s %s 涨停明细：无（现价仍封住涨停的成分股为 0）"
                 % (tag, sector or ""))
        return
    log.info("[接回观察] %s %s 涨停明细 %d只（按连板高度降序）"
             % (tag, sector or "", len(rows)))
    prev_map = prev_map or {}
    for r in rows:
        prev_h = prev_map.get(r["code"])
        if prev_h is None:
            vs = "上窗未封" if prev_map else "当日首窗"
        elif int(r["height"]) > int(prev_h):
            vs = "较上窗高度 %d→%d" % (int(prev_h), int(r["height"]))
        elif int(r["height"]) < int(prev_h):
            vs = "较上窗高度回落 %d→%d" % (int(prev_h), int(r["height"]))
        else:
            vs = "较上窗续封 高度%d" % int(r["height"])
        px = "无" if r["px"] is None else "%.3f" % fnum(r["px"])
        hi = "无" if r["high"] is None else "%.3f" % fnum(r["high"])
        up_px = r.get("up_px")
        if not up_px and r.get("pc"):
            raw_up = fnum(r.get("pc")) * (1 + limit_up_pct(r["code"], r.get("name") or "") / 100.0)
            up_px = round_limit_px(r["code"], raw_up, side="sell") or raw_up
        up = "无" if not up_px else "%.3f" % fnum(up_px)
        log.info("[接回观察] %s 涨停 %s 高度=%d 现价=%s 最高=%s 涨停价=%s 涨幅=%s %s"
                 % (tag, _obs_stock_label(r["code"], stocks_meta), r["height"],
                    px, hi, up, _obs_fmt_pct(r["ret"]), vs))


def _obs_log_opened_rows(tag, sector, opened):
    if not opened:
        log.info("[接回观察] %s %s 触板未封：无" % (tag, sector or ""))
        return
    log.info("[接回观察] %s %s 触板未封 %d只（最高价触及涨停，现价已打开）"
             % (tag, sector or "", len(opened)))
    for code, nm, ret, px, hi in opened:
        label = ("%s %s" % (code, nm)) if nm else str(code)
        px_s = "无" if px is None else "%.3f" % fnum(px)
        hi_s = "无" if hi is None else "%.3f" % fnum(hi)
        log.info("[接回观察] %s 开板 %s 现价=%s 最高=%s 涨幅=%s"
                 % (tag, label, px_s, hi_s, _obs_fmt_pct(ret)))


def _obs_log_limit_changes(tag, sector, cur_map, prev_map, stocks_meta):
    if prev_map is None:
        log.info("[接回观察] %s %s 涨停变化：当日首窗，无上一窗可比" % (tag, sector or ""))
        return
    cur_map = cur_map or {}
    prev_map = prev_map or {}
    new_codes = [c for c in cur_map if c not in prev_map]
    gone_codes = [c for c in prev_map if c not in cur_map]
    up_codes = [c for c in cur_map if c in prev_map and int(cur_map[c]) > int(prev_map[c])]
    down_codes = [c for c in cur_map if c in prev_map and int(cur_map[c]) < int(prev_map[c])]
    same_n = sum(1 for c in cur_map if c in prev_map and int(cur_map[c]) == int(prev_map[c]))

    def _labs(codes):
        if not codes:
            return "无"
        return "、".join(_obs_stock_label(c, stocks_meta) for c in codes)

    log.info("[接回观察] %s %s 较上窗：新封%d %s；开板%d %s；高度上升%d %s；高度回落%d %s；续封且高度不变%d"
             % (tag, sector or "",
                len(new_codes), _labs(sorted(new_codes)),
                len(gone_codes), _labs(sorted(gone_codes)),
                len(up_codes), _labs(sorted(up_codes)),
                len(down_codes), _labs(sorted(down_codes)),
                same_n))


def _obs_prev_book():
    day = today_str()
    book = STATE.get("obs_win_prev")
    if not isinstance(book, dict) or book.get("day") != day:
        book = {"day": day, "sectors": {}, "sessions": {}, "holdings": {}}
        STATE["obs_win_prev"] = book
    book.setdefault("sectors", {})
    book.setdefault("sessions", {})
    book.setdefault("holdings", {})
    return book


def _obs_log_sector_l2(hm, sector, sec, snaps, params):
    """板块当日累计大单的本窗增量。只给日志，不改卖出会话的 L2 锚点。"""
    book = _obs_prev_book()
    rec = book["sectors"].setdefault(sector, {})
    cum = _obs_sector_l2_cum(sec, snaps, params)
    if cum is None:
        if _engine_is_backtest() is True or STATE.get("l2_api_missing"):
            why = "回测无 get_individual_transaction"
        else:
            why = "本窗逐笔未取到"
        log.info("[接回观察] %s %s 本窗L2大单净额不可用（%s）" % (hm, sector, why))
        rec["l2_ok"] = False
        return
    if not rec.get("l2_set"):
        rec["l2_set"] = True
        rec["l2_cum"] = dict(cum)
        rec["l2_prev_net"] = None
        rec["l2_ok"] = True
        log.info("[接回观察] %s %s 本窗L2首窗仅建锚点：当日累计大单买%s 卖%s 净额%s；本窗净额尚未形成"
                 % (hm, sector, _obs_fmt_amt(cum.get("buy")), _obs_fmt_amt(cum.get("sell")),
                    _obs_fmt_amt(fnum(cum.get("buy")) - fnum(cum.get("sell")))))
        return
    prev = rec.get("l2_cum") or {"buy": 0.0, "sell": 0.0}
    buy = fnum(cum.get("buy")) - fnum(prev.get("buy"))
    sell = fnum(cum.get("sell")) - fnum(prev.get("sell"))
    net = buy - sell
    prev_net = rec.get("l2_prev_net")
    if prev_net is None:
        vs = "上一有效窗无净额"
    else:
        vs = "上窗净额%s，差额%s" % (_obs_fmt_amt(prev_net), _obs_fmt_amt(net - fnum(prev_net)))
        if fnum(prev_net) < 0 <= net:
            vs += "，本窗由负转正"
        elif fnum(prev_net) > 0 >= net and net < 0:
            vs += "，本窗由正转负"
    log.info("[接回观察] %s %s 本窗大单买%s 卖%s 净额%s（%s）"
             % (hm, sector, _obs_fmt_amt(buy), _obs_fmt_amt(sell), _obs_fmt_amt(net), vs))
    rec["l2_cum"] = dict(cum)
    rec["l2_prev_net"] = net
    rec["l2_ok"] = True


def _obs_log_sector_window(hm, sector, sec, snaps, prev_closes, stocks_meta, params):
    """一个板块一个 15 分钟窗口的热度、涨停明细和相对上一窗变化。"""
    book = _obs_prev_book()
    prev = book["sectors"].get(sector) or {}
    same_day_prev = prev if prev.get("hm") else None
    limit_map = _obs_sector_limit_stock_map(sec, snaps, prev_closes, stocks_meta)
    heights = sorted((int(h) for h in limit_map.values()), reverse=True)
    max_h = heights[0] if heights else 0
    second_h = heights[1] if len(heights) > 1 else 0
    sb = sector_bar(sec, snaps, prev_closes)
    sec_ret = sb["ret"] if sb else None
    breadth = _obs_sector_quote_breadth(sec, snaps, prev_closes, stocks_meta)
    ladder = "、".join(str(h) for h in heights) if heights else "无"
    prev_ret = None if not same_day_prev else same_day_prev.get("ret")
    prev_n = None if not same_day_prev else same_day_prev.get("limit_n")
    prev_max = None if not same_day_prev else same_day_prev.get("max_h")
    prev_second = None if not same_day_prev else same_day_prev.get("second_h")
    prev_map = None if not same_day_prev else (same_day_prev.get("limit_map") or {})
    log.info("[接回观察] %s 板块窗 %s 等权涨幅%s（较上窗%s） 有效成分%d/%d 涨%d 跌%d 平%d 缺行情%d"
             % (hm, sector, _obs_fmt_pct(sec_ret), _obs_fmt_pp_delta(sec_ret, prev_ret),
                breadth["quoted"], breadth["members"], breadth["up"], breadth["down"],
                breadth["flat"], breadth["missing"]))
    if sb:
        log.info("[接回观察] %s 板块窗 %s 等权实体%s 上影%s 下影%s 上影/实体=%.2f %s 质量分%.3f"
                 % (hm, sector, _obs_fmt_pct(sb.get("body")), _obs_fmt_pct(sb.get("upper")),
                    _obs_fmt_pct(sb.get("lower")), fnum(sb.get("uob")),
                    "阳线" if sb.get("yang") else "阴线", fnum(sb.get("mass"))))
    else:
        log.info("[接回观察] %s 板块窗 %s 等权K线不足（有效成分少于3只）" % (hm, sector))
    log.info("[接回观察] %s 板块窗 %s 涨停%d只（较上窗%s） 最高板%d（较上窗%s） 次高板%d（较上窗%s） 高度列表=%s"
             % (hm, sector, len(limit_map), _obs_fmt_int_delta(len(limit_map), prev_n),
                max_h, _obs_fmt_int_delta(max_h, prev_max),
                second_h, _obs_fmt_int_delta(second_h, prev_second), ladder))
    _obs_log_limit_changes(hm, sector, limit_map, prev_map, stocks_meta)
    _obs_log_limit_stock_rows(hm, sector, limit_map, snaps, prev_closes, stocks_meta, prev_map)
    _obs_log_opened_rows(hm, sector, breadth.get("opened") or [])
    _obs_log_sector_l2(hm, sector, sec, snaps, params)
    for code, meta in (STATE.get("obs_holdings") or {}).items():
        if meta.get("sector") != sector:
            continue
        b = bar_from_snap(snaps.get(code), prev_closes.get(code))
        ret = None if not b else b.get("ret")
        hold_prev = (book.get("holdings") or {}).get(code) or {}
        prev_code_ret = hold_prev.get("ret") if hold_prev.get("day") == today_str() else None
        sealed = code in limit_map
        height = limit_map.get(code)
        log.info("[接回观察] %s 观察持仓 %s 板块=%s 买入日=%s 涨幅%s（较上窗%s） 现价=%s %s"
                 % (hm, _obs_stock_label(code, stocks_meta), sector, meta.get("buy_date") or "无",
                    _obs_fmt_pct(ret), _obs_fmt_pp_delta(ret, prev_code_ret),
                    "无" if not b else "%.3f" % fnum(b.get("c")),
                    ("仍涨停 高度=%s" % height) if sealed else "未涨停"))
        book["holdings"][code] = {"day": today_str(), "ret": ret, "hm": hm}
    rec = book["sectors"].setdefault(sector, {})
    rec.update({
        "hm": hm, "ret": sec_ret, "limit_n": len(limit_map),
        "max_h": max_h, "second_h": second_h, "limit_map": dict(limit_map),
    })


def _obs_log_session_ref(sess):
    p = STATE.get("params") or {}
    stocks_meta = p.get("stocks") or {}
    ref = sess.get("ref_stock_heights") or {}
    tag = "买入参照" if sess.get("phase") == "holding" else "卖出参照"
    log.info("[接回观察] %s %s %s 买入日最高板=%s 次高板=%s 参照涨停%d只"
             % (tag, sess.get("code"), sess.get("sector"),
                sess.get("ref_max_h") if sess.get("ref_max_h") is not None else "无",
                sess.get("ref_second_h") if sess.get("ref_second_h") is not None else "无",
                len(ref)))
    if not ref:
        log.info("[接回观察] %s %s 买入日涨停明细：无" % (tag, sess.get("code")))
        return
    items = sorted(ref.items(), key=lambda kv: (-int(kv[1] or 0), kv[0]))
    for code, height in items:
        log.info("[接回观察] %s涨停 %s 高度=%s"
                 % (tag, _obs_stock_label(code, stocks_meta), height))


def _obs_log_session_window(hm, sess, promos, win, code_ret, sec_ret, snaps, prev_closes,
                            stocks_meta, height_ok, l2_flip_ok, l2_two_buy_ok, l2_pullback_ok,
                            l2_net_ok, price_recover, can_establish):
    book = _obs_prev_book()
    key = "%s|%s|%s" % (sess.get("code"), sess.get("phase") or "", sess.get("sell_date") or "")
    prev = (book.get("sessions") or {}).get(key) or {}
    prev_code = prev.get("code_ret") if prev.get("day") == today_str() else None
    code = sess.get("code")
    b = bar_from_snap(snaps.get(code), prev_closes.get(code))
    if sess.get("phase") == "holding":
        log.info("[接回观察] %s 跟踪会话 %s 板块=%s 阶段=持仓 买入日=%s 剩余观察日=持仓中"
                 % (hm, _obs_stock_label(code, stocks_meta), sess.get("sector"),
                    sess.get("buy_date") or "无"))
    else:
        log.info("[接回观察] %s 跟踪会话 %s 板块=%s 阶段=卖出后 卖出日=%s 卖因=%s 剩余观察日=%s"
                 % (hm, _obs_stock_label(code, stocks_meta), sess.get("sector"),
                    sess.get("sell_date"), sess.get("sell_reason") or "无",
                    sess.get("days_left")))
    log.info("[接回观察] %s 跟踪会话 %s 个股涨幅%s（较上窗%s） 现价=%s 板块涨幅%s 启动时个股=%s 启动时板块=%s"
             % (hm, code, _obs_fmt_pct(code_ret), _obs_fmt_pp_delta(code_ret, prev_code),
                "无" if not b else "%.3f" % fnum(b.get("c")),
                _obs_fmt_pct(sec_ret),
                _obs_fmt_pct(sess.get("obs_start_code_ret")),
                _obs_fmt_pct(sess.get("obs_start_sector_ret"))))
    log.info("[接回观察] %s 跟踪会话 %s 高度标签=%s 买入日最高板=%s 次高板=%s 会话已见高度=%s"
             % (hm, code, sess.get("height_tag") or "无",
                sess.get("ref_max_h") if sess.get("ref_max_h") is not None else "无",
                sess.get("ref_second_h") if sess.get("ref_second_h") is not None else "无",
                "、".join(str(h) for h in (sess.get("ladder_cum") or [])) or "无"))
    if promos:
        bits = []
        for pcode, rh, ch in promos:
            bits.append("%s %s→%s" % (_obs_stock_label(pcode, stocks_meta), rh, ch))
        log.info("[接回观察] %s 跟踪会话 %s 连板晋级%d只：%s"
                 % (hm, code, len(promos), "；".join(bits)))
    else:
        log.info("[接回观察] %s 跟踪会话 %s 连板晋级：无" % (hm, code))
    ref = sess.get("ref_stock_heights") or {}
    broken = []
    held = []
    for pcode, rh in ref.items():
        bb = bar_from_snap(snaps.get(pcode), prev_closes.get(pcode))
        nm = _obs_stock_name(pcode, stocks_meta)
        sealed = bool(bb) and is_limit_up(bb.get("pc"), bb["c"], bb["c"], pcode, nm, bb.get("up_px"))
        if sealed:
            ch = _obs_lianban_height(pcode, nm)
            held.append("%s 参照%s 现高度%s 涨幅%s" % (
                _obs_stock_label(pcode, stocks_meta), rh, ch,
                _obs_fmt_pct(None if not bb else bb.get("ret"))))
        else:
            broken.append("%s 参照高度%s 现涨幅%s" % (
                _obs_stock_label(pcode, stocks_meta), rh,
                _obs_fmt_pct(None if not bb else bb.get("ret"))))
    log.info("[接回观察] %s 跟踪会话 %s 参照股仍涨停%d只：%s"
             % (hm, code, len(held), "；".join(held) if held else "无"))
    log.info("[接回观察] %s 跟踪会话 %s 参照股已开板%d只：%s"
             % (hm, code, len(broken), "；".join(broken) if broken else "无"))
    log.info("[接回观察] %s 跟踪会话 %s 价格：见过回落=%s 个股最低=%s 板块最低=%s 已收回=%s 收回时个股=%s 收回时板块=%s 回调中=%s 本窗收回条件=%s"
             % (hm, code,
                "是" if sess.get("low_seen") else "否",
                _obs_fmt_pct(sess.get("low_code_pct")),
                _obs_fmt_pct(sess.get("low_sector_ret")),
                "是" if sess.get("price_recovered") else "否",
                _obs_fmt_pct(sess.get("recover_code_pct")),
                _obs_fmt_pct(sess.get("recover_sector_ret")),
                "是" if sess.get("in_pullback") else "否",
                "是" if price_recover else "否"))
    if win is None:
        if _engine_is_backtest() is True or STATE.get("l2_api_missing"):
            why = "回测无 get_individual_transaction"
        else:
            why = "本窗逐笔未取到"
        log.info("[接回观察] %s 跟踪会话 %s 判定用L2不可用（%s）；回测放行=%s"
                 % (hm, code, why, "是" if _obs_l2_relax() else "否"))
    elif win.get("anchor_only"):
        log.info("[接回观察] %s 跟踪会话 %s 判定用L2首窗仅建锚点，本窗净额不参与转正"
                 % (hm, code))
    else:
        prev_net = prev.get("win_net") if prev.get("day") == today_str() else None
        log.info("[接回观察] %s 跟踪会话 %s 判定用本窗大单买%s 卖%s 净额%s 上窗净额=%s"
                 % (hm, code, _obs_fmt_amt(win.get("buy")), _obs_fmt_amt(win.get("sell")),
                    _obs_fmt_amt(win.get("net")),
                    "无" if prev_net is None else _obs_fmt_amt(prev_net)))
    def _l2_cond(ok):
        if _obs_l2_relax():
            return "回测放行" if ok else "未过"
        return "过" if ok else "未过"

    log.info("[接回观察] %s 跟踪会话 %s 本窗条件 高度晋级=%s 两窗大单买大于卖=%s 本窗净额非负=%s 价格收回=%s 回调窗大单=%s 合计=%s 已记成立=%s"
             % (hm, code,
                "过" if height_ok else "未过",
                _l2_cond(l2_two_buy_ok),
                _l2_cond(l2_net_ok),
                "过" if price_recover else "未过",
                _l2_cond(l2_pullback_ok),
                "成立" if can_establish else "未成立",
                "是" if sess.get("rebuy_logged") else "否"))
    book["sessions"][key] = {
        "day": today_str(), "hm": hm, "code_ret": code_ret,
        "win_net": None if (not win or win.get("anchor_only")) else win.get("net"),
    }


def _obs_is_15m_slot(hm):
    try:
        h, m = [int(x) for x in hm.split(":")]
    except Exception:
        return False
    t = h * 60 + m
    if t < 9 * 60 + 30 or (11 * 60 + 30 < t < 13 * 60):
        return False
    if t > 14 * 60 + 45:
        return False
    return (t - 9 * 60 - 30) % OBS_SLOT_MIN == 0


def obs_tick_15m(context, hm, force=False):
    if not force and not _obs_is_15m_slot(hm):
        return
    if STATE.get("obs_last_slot") == hm:
        return
    p = STATE.get("params") or {}
    sectors = {s["name"]: s for s in (p.get("sectors") or [])}
    prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
    stocks_meta = p.get("stocks") or {}
    sessions = list(STATE.get("obs_sessions") or [])
    active = [s for s in sessions if _obs_session_alive(s)]
    hold_secs = set()
    for c, m in (STATE.get("obs_holdings") or {}).items():
        if m.get("sector"):
            hold_secs.add(m["sector"])
    for s in active:
        hold_secs.add(s.get("sector"))
    if not hold_secs:
        return
    STATE["obs_last_slot"] = hm
    codes = []
    for name in hold_secs:
        sec = sectors.get(name)
        if sec:
            codes.extend(sec.get("codes") or [])
    for s in active:
        codes.append(s.get("code"))
    for c in (STATE.get("obs_holdings") or {}):
        codes.append(c)
    snaps = get_snaps(list(dict.fromkeys(codes)))

    for name in sorted(hold_secs):
        sec = sectors.get(name)
        if not sec:
            continue
        try:
            _obs_log_sector_window(hm, name, sec, snaps, prev_closes, stocks_meta, p)
        except Exception as e:
            log.info("[接回观察] %s 板块窗明细打印失败 %s：%s" % (hm, name, e))

    for sess in active:
        sec = sectors.get(sess.get("sector"))
        if not sec:
            continue
        code = sess.get("code")
        hs = _obs_sector_limit_heights(sec, snaps, prev_closes, stocks_meta)
        tag, promos = _obs_eval_height_tag(sess, sec, snaps, prev_closes, stocks_meta)
        sess["height_tag"] = tag
        ladder = sess.setdefault("ladder_cum", [])
        for h in hs:
            if h > 0 and h not in ladder:
                ladder.append(h)
        code_ret = _obs_code_ret(code, snaps, prev_closes)
        sec_ret = _obs_sector_bar_ret(sec, snaps, prev_closes)

        win = _obs_window_sector_big_net(sec, sess, snaps, p)
        win_anchor = bool(win and win.get("anchor_only"))
        if win_anchor:
            log.info("[接回观察] %s 首窗仅建 L2 锚点，不参与转正判断" % hm)

        if not win_anchor:
            if sess.get("obs_start_code_ret") is None and code_ret is not None:
                sess["obs_start_code_ret"] = code_ret
            if sess.get("obs_start_sector_ret") is None and sec_ret is not None:
                sess["obs_start_sector_ret"] = sec_ret

        if code_ret is not None:
            low = sess.get("low_code_pct")
            new_low = code_ret if low is None else min(low, code_ret)
            start_c = sess.get("obs_start_code_ret")
            if start_c is not None:
                if code_ret < start_c - 1e-6:
                    sess["low_seen"] = True
                elif low is not None and new_low < low - 1e-6:
                    sess["low_seen"] = True
            sess["low_code_pct"] = new_low
        if sec_ret is not None:
            low_s = sess.get("low_sector_ret")
            new_low_s = sec_ret if low_s is None else min(low_s, sec_ret)
            start_s = sess.get("obs_start_sector_ret")
            if start_s is not None:
                if sec_ret < start_s - 1e-6:
                    sess["low_seen"] = True
                elif low_s is not None and new_low_s < low_s - 1e-6:
                    sess["low_seen"] = True
            sess["low_sector_ret"] = new_low_s

        win_net = win["net"] if win else None
        win_buy = fnum(win.get("buy")) if win else 0.0
        win_sell = fnum(win.get("sell")) if win else 0.0
        sess.setdefault("windows", []).append({
            "hm": hm, "net": win_net, "win_buy": win_buy, "win_sell": win_sell,
            "anchor_only": win_anchor, "height_tag": tag,
            "code_ret": code_ret, "sector_ret": sec_ret,
        })

        height_ok = _obs_height_alive_for_rebuy(tag)

        l2_flip_ok = l2_two_buy_ok = l2_pullback_ok = True
        if not _obs_l2_relax():
            if win is None or win_anchor:
                l2_flip_ok = l2_two_buy_ok = False
            else:
                stage = int(sess.get("flip_stage") or 0)
                if stage >= 2 and win_net is not None and win_net < 0:
                    sess["flip_stage"] = 0
                    sess["flip_first_win"] = None
                    stage = 0
                    l2_flip_ok = l2_two_buy_ok = False
                pn = sess.get("prev_window_net")
                if stage == 0 and pn is not None and win_net is not None and pn < 0 and win_net > 0:
                    first = dict(win)
                    first.pop("anchor_only", None)
                    sess["flip_stage"] = 1
                    sess["flip_first_win"] = first
                    stage = 1
                    l2_flip_ok = False
                elif stage == 1 and win_net is not None and win_net <= 0:
                    sess["flip_stage"] = 0
                    sess["flip_first_win"] = None
                    l2_flip_ok = l2_two_buy_ok = False
                elif stage == 1 and win_net is not None and win_net > 0:
                    first = sess.get("flip_first_win") or {}
                    f_b, f_s = fnum(first.get("buy")), fnum(first.get("sell"))
                    if f_b > f_s and win_buy > win_sell:
                        sess["flip_stage"] = 2
                        l2_flip_ok = True
                        l2_two_buy_ok = True
                    else:
                        l2_flip_ok = l2_two_buy_ok = False
                elif stage >= 2:
                    if win_net is not None and win_net < 0:
                        l2_flip_ok = l2_two_buy_ok = False
                    else:
                        l2_flip_ok = l2_two_buy_ok = (win_buy > win_sell)
                else:
                    l2_flip_ok = l2_two_buy_ok = False
        else:
            if win is None and not win_anchor:
                _log_backtest_l2_pass("接回观察15分钟大单净额")
            if not win_anchor:
                l2_flip_ok = l2_two_buy_ok = True
            else:
                l2_flip_ok = l2_two_buy_ok = False

        price_recover = False
        if sess.get("low_seen"):
            lc, ls = sess.get("low_code_pct"), sess.get("low_sector_ret")
            if code_ret is not None and sec_ret is not None and lc is not None and ls is not None:
                if (code_ret >= lc + OBS_RECOVER_BUMP and sec_ret >= ls + OBS_RECOVER_BUMP):
                    price_recover = True
                    if not sess.get("price_recovered"):
                        sess["price_recovered"] = True
                        sess["recover_code_pct"] = code_ret
                        sess["recover_sector_ret"] = sec_ret
                        sess["in_pullback"] = False
                        log.info("[接回观察] 价格收回成立（口径：较会话最低涨幅高出≥%.1f个百分点）"
                                 % OBS_RECOVER_BUMP)

        if sess.get("price_recovered"):
            rc, rs = sess.get("recover_code_pct"), sess.get("recover_sector_ret")
            if code_ret is not None and rc is not None and code_ret <= rc - OBS_PULLBACK_DROP:
                sess["in_pullback"] = True
            if sec_ret is not None and rs is not None and sec_ret <= rs - OBS_PULLBACK_DROP:
                sess["in_pullback"] = True
        if sess.get("in_pullback"):
            if not _obs_l2_relax():
                l2_pullback_ok = win is not None and win_net is not None and win_net >= 0
            else:
                _log_backtest_l2_pass("接回观察回调窗大单净额")

        l2_net_ok = (win_net is None or win_net >= 0) if not _obs_l2_relax() else True
        if win_anchor:
            l2_net_ok = False
        can_establish = (height_ok and l2_two_buy_ok and l2_net_ok and price_recover
                         and l2_pullback_ok and (l2_flip_ok or _obs_l2_relax()))
        if can_establish and sess.get("phase") == "holding":
            if not sess.get("hold_establish_logged"):
                sess["hold_establish_logged"] = True
                log.info("[接回观察] 持仓观察条件成立 code=%s sector=%s hm=%s 高度=%s（仍持仓，只记录）"
                         % (code, sess.get("sector"), hm, tag))
        elif can_establish and not sess.get("rebuy_logged"):
            sess["rebuy_logged"] = True
            log.info("[接回观察] ★成立 code=%s sector=%s hm=%s 高度=%s（收回口径≥%.1fpp）"
                     % (code, sess.get("sector"), hm, tag, OBS_RECOVER_BUMP))
            if REBUY_OBS_AUTO_ORDER:
                log.info("[接回观察] REBUY_OBS_AUTO_ORDER=True 但未实现自动接回单（请手工）")

        try:
            _obs_log_session_window(
                hm, sess, promos, win, code_ret, sec_ret, snaps, prev_closes, stocks_meta,
                height_ok, l2_flip_ok, l2_two_buy_ok, l2_pullback_ok, l2_net_ok,
                price_recover, can_establish)
        except Exception as e:
            log.info("[接回观察] %s 跟踪会话明细打印失败 %s：%s" % (hm, code, e))

        if win_net is not None and not win_anchor:
            sess["prev_window_net"] = win_net

    STATE["obs_sessions"] = active
    save_obs_state()


def obs_roll_sessions_eod():
    day = today_str()
    tdates = _obs_trade_dates()
    for sess in STATE.get("obs_sessions") or []:
        if sess.get("phase") == "holding" or sess.get("days_left") is None:
            continue
        if str(sess.get("sell_date")) == day and sess.get("days_left") == OBS_POST_SELL_DAYS:
            sess["days_left"] = OBS_POST_SELL_DAYS
        elif str(sess.get("sell_date")) < day:
            if tdates and day in tdates:
                idx = tdates.index(day) if day in tdates else -1
                sidx = tdates.index(str(sess.get("sell_date"))) \
                    if str(sess.get("sell_date")) in tdates else -1
                if idx >= 0 and sidx >= 0:
                    sess["days_left"] = OBS_POST_SELL_DAYS - (idx - sidx)
            else:
                sess["days_left"] = int(sess.get("days_left", 0)) - 1
    STATE["obs_sessions"] = [s for s in (STATE.get("obs_sessions") or [])
                             if _obs_session_alive(s)]
    save_obs_state()


# 融合层：市场级 B_pass / 加速买 / 禁买 / 14:50 结构接回
# ═══════════════════════════════════════════════════════════════════════════

def _fusion_schedule_hhmm():
    times = []
    h, m = 9, 35
    while (h, m) <= (11, 30):
        times.append("%02d:%02d" % (h, m))
        m += 5
        if m >= 60:
            h += 1
            m -= 60
    h, m = 13, 0
    while (h, m) <= (14, 40):
        times.append("%02d:%02d" % (h, m))
        m += 5
        if m >= 60:
            h += 1
            m -= 60
    return times


FUSION_SCHEDULE_HHMM = _fusion_schedule_hhmm()


def _b_judge_tag(sec_rise, idx_rise):
    try:
        sec_rise = float(sec_rise)
        idx_rise = float(idx_rise)
    except Exception:
        return "差"
    if sec_rise > idx_rise:
        return "优" if sec_rise > 0 else "中上"
    if sec_rise > 0:
        return "次优"
    if idx_rise > 0:
        return "中下"
    return "差"


def _b_strength_score(ret_frac, is_up):
    if is_up:
        return B_STRENGTH_LIMIT_UP_SCORE
    if ret_frac >= B_STRENGTH_RISE9_THRESHOLD:
        return B_STRENGTH_RISE9_SCORE
    if ret_frac >= B_STRENGTH_RISE8_THRESHOLD:
        return B_STRENGTH_RISE8_SCORE
    if ret_frac >= B_STRENGTH_RISE7_THRESHOLD:
        return B_STRENGTH_RISE7_SCORE
    return 0


def _b_judge_sentiment(sector_stats):
    big = [s for s in sector_stats if s.get("stock_count", 0) > B_LARGE_SECTOR_MIN_SIZE]
    mid = [s for s in sector_stats if s.get("stock_count", 0) > max(30, B_LARGE_SECTOR_MIN_SIZE // 2)]
    if big:
        big_good = [s for s in big if s["tag"] in ("优", "次优")]
        big_bad = [s for s in big if s["tag"] == "差"]
        big_weak = [s for s in big if s["tag"] == "中下"]
        big_good_ratio = len(big_good) / float(len(big))
        big_bad_ratio = len(big_bad) / float(len(big))
        has_big_opt = any(s["tag"] == "优" for s in big)
        if big_good_ratio >= 0.5 and len(big_bad) == 0 and len(big_weak) <= 2:
            return "buy"
        if 0 < big_good_ratio < 0.5 and len(big_bad) == 0:
            if mid:
                mid_good = [s for s in mid if s["tag"] in ("优", "次优")]
                if len(mid_good) / float(len(mid)) > 0.5:
                    return "neutral_bull"
        if big_bad_ratio > 0.5 and not has_big_opt:
            return "sell"
        if 0 < big_bad_ratio < 0.5 and not has_big_opt:
            if mid:
                mid_bad = [s for s in mid if s["tag"] == "差"]
                if len(mid_bad) / float(len(mid)) > 0.5:
                    return "neutral_bear"
    if sector_stats:
        good = [s for s in sector_stats if s["tag"] in ("优", "次优")]
        bad = [s for s in sector_stats if s["tag"] == "差"]
        if len(good) / float(len(sector_stats)) >= 0.5 and not bad:
            return "buy"
        if len(good) / float(len(sector_stats)) >= 0.4 and len(bad) == 0:
            return "neutral_bull"
    return "volatility"


def eval_b_pass(hm=None, snaps=None, prev_closes=None):
    """市场级 B_pass（不必与 A 同板块）。按 hm 缓存。"""
    hm = hm or "?"
    cached = (STATE.get("b_pass_cache") or {}).get(hm)
    if cached is not None:
        return bool(cached.get("pass")), cached

    p = STATE.get("params") or {}
    sectors = p.get("sectors") or []
    if not sectors:
        detail = {"pass": False, "why": "无板块参数"}
        STATE.setdefault("b_pass_cache", {})[hm] = detail
        return False, detail

    if prev_closes is None:
        prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}
    if snaps is None:
        codes = []
        for sec in sectors:
            codes.extend(sec.get("codes") or [])
            if sec.get("etf"):
                codes.append(sec["etf"])
        codes.extend(["000001.SS", "399001.SZ"])
        snaps = get_snaps(list(dict.fromkeys(codes)))

    sh_prev = None
    shp = (p.get("index") or {}).get("000001.SS") or {}
    if shp.get("closes"):
        sh_prev = shp["closes"][-1]
    idx_bar = idx_live_bar("000001.SS", sh_prev, snaps) or bar_from_snap(
        snaps.get("000001.SS"), sh_prev)
    if not idx_bar:
        if _is_live():
            detail = {"pass": False, "why": "上证快照缺失，B 不通过"}
            STATE.setdefault("b_pass_cache", {})[hm] = detail
            return False, detail
        idx_rise = 0.0
    else:
        idx_rise = idx_bar["ret"] / 100.0

    stocks_meta = p.get("stocks") or {}
    sector_stats = []
    for sec in sectors:
        name = sec.get("name") or ""
        codes = list(sec.get("codes") or [])
        strength = 0
        rises = []
        for code in codes:
            s = snaps.get(code)
            b = bar_from_snap(s, prev_closes.get(code))
            if not b:
                continue
            ret_frac = b["ret"] / 100.0
            rises.append(ret_frac)
            nm = (stocks_meta.get(code) or {}).get("name") or ""
            up = is_limit_up(b.get("pc"), b["c"], b["h"], code, nm)
            strength += _b_strength_score(ret_frac, up)
        if not rises:
            continue
        sec_rise = sum(rises) / float(len(rises))
        tag = _b_judge_tag(sec_rise, idx_rise)
        sector_stats.append({
            "name": name, "tag": tag, "strength": strength,
            "stock_count": len(codes), "sec_rise": sec_rise,
            "etf": sec.get("etf"), "codes": codes, "sec_obj": sec,
        })

    if not sector_stats:
        detail = {"pass": False, "why": "板块统计为空"}
        STATE.setdefault("b_pass_cache", {})[hm] = detail
        return False, detail

    sentiment = _b_judge_sentiment(sector_stats)
    broad = [s for s in sector_stats if s["name"] not in B_BROAD_EXCLUDED] or sector_stats
    good_n = len([s for s in broad if s["tag"] in ("优", "次优")])
    broad_ratio = good_n / float(len(broad))

    if sentiment not in ("buy", "neutral_bull"):
        detail = {"pass": False, "why": "情绪=%s" % sentiment,
                  "sentiment": sentiment, "breadth": broad_ratio}
        STATE.setdefault("b_pass_cache", {})[hm] = detail
        return False, detail
    if broad_ratio < B_THEME_BUY_NORMAL_BREADTH:
        detail = {"pass": False,
                  "why": "广度%.1f%%<%.0f%%" % (broad_ratio * 100, B_THEME_BUY_NORMAL_BREADTH * 100),
                  "sentiment": sentiment, "breadth": broad_ratio}
        STATE.setdefault("b_pass_cache", {})[hm] = detail
        return False, detail

    eligible = [s for s in sector_stats
                if s["tag"] in ("优", "次优") and s["strength"] >= B_STRENGTH_PARTIAL_MIN]
    if not eligible:
        eligible = [s for s in sector_stats if s["tag"] in ("优", "次优") and s["strength"] > 0]
    if not eligible:
        detail = {"pass": False, "why": "无优/次优强板块",
                  "sentiment": sentiment, "breadth": broad_ratio}
        STATE.setdefault("b_pass_cache", {})[hm] = detail
        return False, detail

    eligible.sort(key=lambda x: -x["strength"])
    top = eligible[0]
    fund, fsrc = sector_fund_buy(top["sec_obj"], snaps, p)
    l2_ok = fund is not None and fund > 0
    if not l2_ok:
        if _buy_path_l2_relax():
            fund = BACKTEST_L2_PASS_FUND
            l2_ok = True
            fsrc = "backtest_pass"
            _log_backtest_l2_pass("加速B头名%s fund" % top["name"])
        else:
            detail = {"pass": False,
                      "why": "头名%s L2未过 fund=%s(%s)" % (
                          top["name"], "无" if fund is None else "%+.2f亿" % fund, fsrc),
                      "sentiment": sentiment, "breadth": broad_ratio, "top": top["name"]}
            STATE.setdefault("b_pass_cache", {})[hm] = detail
            return False, detail

    detail = {"pass": True,
              "why": "情绪%s 广度%.1f%% 头名%s 强度%d fund%+.2f亿" % (
                  sentiment, broad_ratio * 100, top["name"], top["strength"], fund),
              "sentiment": sentiment, "breadth": broad_ratio,
              "top": top["name"], "strength": top["strength"], "fund": fund}
    STATE.setdefault("b_pass_cache", {})[hm] = detail
    return True, detail


def eval_a_executable(hm=None):
    """14:00 常规买用的旧速判可执行结论。不是加速买 A。"""
    hm = hm or "?"
    cached = (STATE.get("a_exec_cache") or {}).get(hm)
    if cached is not None:
        return cached
    try:
        res = brief_judge()
    except Exception as e:
        log.error("[融合][%s] A速判异常：%s" % (hm, e))
        res = {"decision": "不开", "target": None, "text": "异常", "sector": None, "why": [str(e)]}
    ok = bool(res and res.get("decision") in ("开ETF", "打股") and res.get("target"))
    out = {"ok": ok, "res": res}
    STATE.setdefault("a_exec_cache", {})[hm] = out
    # 可买信号本身不记 a_pass_day；只有加速买/常规买真正登记买入后才记
    return out


def _load_a_pass_history():
    # 回测重跑时旧文件可能改不动；本次运行只认启动后写入的内存记录
    if STATE.get("bt_fresh_state"):
        mem = STATE.get("a_pass_hist_mem") or {}
        out = {}
        for k, v in mem.items():
            out[str(k)] = bool(v)
        return out
    raw = research_read_json(A_PASS_DAY_FILE)
    if not isinstance(raw, dict):
        return {}
    days = raw.get("days") if isinstance(raw.get("days"), dict) else raw
    out = {}
    for k, v in (days or {}).items():
        out[str(k)] = bool(v)
    return out


def _save_a_pass_day_today():
    hist = _load_a_pass_history()
    # 统一 YYYYMMDD，避免历史文件混用横线日期导致裁剪/比对异常
    norm = {_day_key(k): bool(v) for k, v in (hist or {}).items() if _day_key(k)}
    norm[today_str()] = bool(STATE.get("a_pass_day"))
    keys = sorted(norm.keys())
    if len(keys) > 40:
        for k in keys[:-40]:
            norm.pop(k, None)
    if STATE.get("bt_fresh_state"):
        STATE["a_pass_hist_mem"] = dict(norm)
    research_write_json(A_PASS_DAY_FILE, {"days": norm, "updated": today_str()})


def _mark_a_bought():
    """A 买入已登记：立刻落盘，避免 14:45 前重启丢失。"""
    STATE["a_pass_day"] = True
    try:
        _save_a_pass_day_today()
    except Exception as e:
        log.error("[落盘] a_pass_day 即时写入失败：%s" % e)


def _bought_a_today():
    """今日是否已有 A 开仓（接回仓不算）。"""
    today = today_str()
    for pos in (STATE.get("positions") or {}).values():
        if not isinstance(pos, dict):
            continue
        if pos.get("rebought_half"):
            continue
        if _day_key(pos.get("open_date")) == today:
            return True
    return False


def _restore_a_bought_today():
    """重启后只在今日确实买过 A 时恢复标记；旧文件里的“仅信号”不恢复。"""
    if _bought_a_today():
        STATE["a_pass_day"] = True
        log.info("[启动·融合] 今日已买入 A，恢复 a_pass_day=True")
        return
    hist = _load_a_pass_history()
    hist_n = {_day_key(k): bool(v) for k, v in (hist or {}).items() if _day_key(k)}
    if hist_n.get(today_str()) and not _bought_a_today():
        # 旧口径可能把“出现信号”写成 True；今日没有买入则改回 False
        STATE["a_pass_day"] = False
        try:
            _save_a_pass_day_today()
            log.info("[启动·融合] 今日无 A 买入，已把 a_pass_day 改回 False")
        except Exception as e:
            log.error("[启动·融合] 校正 a_pass_day 失败：%s" % e)


def _day_key(d):
    s = str(d or "").replace("-", "").replace("/", "").replace(" ", "")
    return s[:8] if len(s) >= 8 else s


def _prev_trade_days(n=2):
    """回推最近 n 个交易日（不含今日）。优先交易日历，其次参数包 trade_dates / 指数 bars。"""
    today = today_str()
    before = [d for d in _trade_days_until_today(n + 1) if d < today]
    if len(before) >= n:
        return before[-n:]
    p = STATE.get("params") or {}
    cal = [_day_key(d) for d in (p.get("trade_dates") or []) if _day_key(d)]
    if not cal:
        for code in ("000001.SS", "399001.SZ"):
            idx = (p.get("index") or {}).get(code) or {}
            # 行情自建包指数没有 dates 字段，日期在 bars[*][0]
            dates = idx.get("dates") or []
            if not dates:
                dates = [b[0] for b in (idx.get("bars") or []) if b]
            if dates:
                cal = [_day_key(d) for d in dates if _day_key(d)]
                break
    if not cal:
        # PTrade 交易日历兜底
        got = []
        for i in range(1, n + 3):
            try:
                d = get_trading_day(-i)
            except Exception:
                d = None
            dk = _day_key(d)
            if dk and dk not in got:
                got.append(dk)
            if len(got) >= n:
                break
        if got:
            return sorted(got)[-n:]
        last = _day_key(p.get("last_data_date") or "")
        return [last] if last else []
    past = sorted(set(d for d in cal if d and d < today))
    if not past:
        past = sorted(set(cal))
    # 参数包滞后时，把它截止日之后到昨天的工作日补上，避免回看错位
    try:
        cur = datetime.datetime.strptime(past[-1], "%Y%m%d") + datetime.timedelta(days=1)
        end = datetime.datetime.strptime(today, "%Y%m%d")
        while cur < end:
            if cur.weekday() < 5:
                past.append(cur.strftime("%Y%m%d"))
            cur += datetime.timedelta(days=1)
    except Exception:
        pass
    return past[-n:] if len(past) >= n else past


def _prior_blocks_accel():
    return bool(PRIOR_A_BLOCKS_ACCEL or PRIOR_A_BLOCKS_ALL_BUYS)


def _prior_blocks_regular():
    return bool(PRIOR_A_BLOCKS_REGULAR or PRIOR_A_BLOCKS_ALL_BUYS)


def _index_day_ohlc(code, day):
    """取指数某一已收盘日的开、高、收。盘中优先日线，初始化阶段退回参数包 bars。"""
    day = _day_key(day)
    try:
        for d, o, h, _l, c in hist_bars_done(code, HIST_DAYS):
            if _day_key(d) == day and o > 0 and c > 0 and h > 0:
                return o, h, c
    except Exception:
        pass
    p = STATE.get("params") or {}
    idx = (p.get("index") or {}).get(code) or {}
    for b in (idx.get("bars") or []):
        if not b or len(b) < 5:
            continue
        if _day_key(b[0]) == day:
            o, h, c = fnum(b[1]), fnum(b[2]), fnum(b[4])
            if o > 0 and c > 0 and h > 0:
                return o, h, c
    return None


def _index_yang_clean(o, h, c):
    """收盘阳线，且上影÷实体 < UOB_MAX（0.55）。返回 (是否合格, 说明)。"""
    if not (c > o):
        return False, "阴"
    body = c - o
    upper = h - max(o, c)
    if upper < 0:
        upper = 0.0
    uob = (upper / body) if body > 1e-12 else 999.0
    if uob >= UOB_MAX:
        return False, "阳但上影÷实体%.2f" % uob
    return True, "阳/上影%.2f" % uob


def _prior_day_both_yang(day):
    """昨日或前日：上证、深证收盘都是阳线，且上影÷实体都 <0.55。缺 K 线则未确认。"""
    bits = []
    ok = True
    for code, name in (("000001.SS", "上证"), ("399001.SZ", "深证")):
        bar = _index_day_ohlc(code, day)
        if not bar:
            return False, "%s%sK线缺失" % (_day_key(day), name)
        clean, why = _index_yang_clean(*bar)
        bits.append("%s%s" % (name, why))
        if not clean:
            ok = False
    return ok, "%s%s" % (_day_key(day), "、".join(bits))


def refresh_buy_blocked():
    hist = _load_a_pass_history()
    # 统一成 YYYYMMDD，避免参数包日期带横线对不上
    hist_n = {_day_key(k): bool(v) for k, v in (hist or {}).items() if _day_key(k)}
    prevs = _prev_trade_days(2)
    blocked = False
    reason_bits = []
    accel_bits = []
    if _prior_blocks_accel() or _prior_blocks_regular():
        for d in prevs:
            dk = _day_key(d)
            if not hist_n.get(dk):
                continue
            blocked = True
            reason_bits.append(dk)
            both, yang_txt = _prior_day_both_yang(dk)
            if both:
                accel_bits.append(yang_txt)
            else:
                log.info("[融合] %s 有买入，但%s，该日不构成禁加速" % (dk, yang_txt))
    STATE["buy_blocked"] = blocked
    STATE["buy_blocked_reason"] = ("T-1/T-2 已买入A：" + "、".join(reason_bits)) if blocked else ""
    STATE["accel_blocked"] = bool(accel_bits) and _prior_blocks_accel()
    STATE["accel_blocked_reason"] = ("买入日双阳且上影合格：" + "；".join(accel_bits)) if accel_bits else ""
    if STATE["accel_blocked"]:
        log.info("[融合] 禁加速买（%s）" % STATE["accel_blocked_reason"])
    elif blocked:
        log.info("[融合] 前两日有买入（%s），但买入日上证深证未同时满足阳线且上影÷实体<%.2f，不禁加速"
                 % ("、".join(reason_bits), UOB_MAX))
    else:
        log.info("[融合] buy_blocked=False（回看交易日 %s）" % ("、".join(prevs) or "无"))
    if blocked and _prior_blocks_regular():
        log.info("[融合] 今日禁常规买（%s）" % STATE["buy_blocked_reason"])
    return blocked


def _b_window_ok():
    slots = list(STATE.get("b_pass_slots") or [])
    if len(slots) < ACCEL_LOOKBACK:
        return False, "B档不足%d（现%d）" % (ACCEL_LOOKBACK, len(slots))
    win = slots[-ACCEL_LOOKBACK:]
    trues = sum(1 for _hm, v in win if v)
    last_ok = bool(win[-1][1])
    win_txt = ",".join("%s:%s" % (h, "Y" if v else "N") for h, v in win)
    if ACCEL_REQUIRE_LAST and not last_ok:
        return False, "当前B未过 | 窗=%s" % win_txt
    if trues < ACCEL_NEED:
        return False, "B过%d<%d | 窗=%s" % (trues, ACCEL_NEED, win_txt)
    return True, "B窗%d/%d且当前过 | %s" % (trues, ACCEL_LOOKBACK, win_txt)


def _accel_hist_index_closes(code):
    """行情已收盘序列 [(YYYYMMDD, close)]。hist_bars_done / hist_closes_done 都丢掉今日。

    指数与自建包同源，优先 hist_bars_done（不复权）；取不到再试 hist_closes_done。
    """
    pairs = []
    try:
        for d, _o, _h, _l, c in hist_bars_done(code, HIST_DAYS):
            dk, cf = _day_key(d), fnum(c)
            if dk and cf > 0:
                pairs.append((dk, cf))
    except Exception:
        pairs = []
    if pairs:
        return pairs
    try:
        for d, c in hist_closes_done(code, HIST_DAYS):
            dk, cf = _day_key(d), fnum(c)
            if dk and cf > 0:
                pairs.append((dk, cf))
    except Exception:
        pairs = []
    return pairs


def _accel_params_index_series(code):
    """参数包指数收盘序列，以及包截止日、bars/dates 末日（能取到的）。"""
    p = STATE.get("params") or {}
    idxp = (p.get("index") or {}).get(code) or {}
    closes = [fnum(x) for x in (idxp.get("closes") or []) if fnum(x)]
    last = _day_key(p.get("last_data_date") or "")
    bar_last = ""
    bars = idxp.get("bars") or []
    if bars and bars[-1]:
        bar_last = _day_key(bars[-1][0])
    if not bar_last:
        dates = idxp.get("dates") or []
        if dates:
            bar_last = _day_key(dates[-1])
    return closes, last, bar_last


def _accel_index_series_ok(code, snap_prev):
    """确认上证/深证收盘序列停在上一交易日、不含今日，且涨幅昨收与序列末日同一天。

    返回 dict：ok, why, closes, cutoff, prev, prev_src, series_last。
    序列不可靠时 ok=False，调用方不得用这串 closes 去算 MA5。
    """
    out = {"ok": False, "why": "", "closes": [], "cutoff": "",
           "prev": None, "prev_src": "", "series_last": None}
    today = today_str()
    prev_day = _prev_trade_day()
    if not prev_day:
        out["why"] = "无法确认上一交易日"
        return out

    hist = _accel_hist_index_closes(code)
    src = "行情"
    dates = []
    closes = []
    cutoff = ""
    if hist:
        if any(d >= today for d, _c in hist):
            out["why"] = "行情收盘序列含今日"
            out["cutoff"] = hist[-1][0]
            return out
        dates = [d for d, _c in hist]
        closes = [c for _d, c in hist]
        cutoff = dates[-1]
        if cutoff != prev_day:
            out["why"] = "行情收盘序列截止日%s不是上一交易日%s" % (cutoff, prev_day)
            out["cutoff"] = cutoff
            out["closes"] = closes
            out["series_last"] = closes[-1]
            return out
    else:
        src = "参数包"
        closes, last, bar_last = _accel_params_index_series(code)
        cutoff = last
        out["cutoff"] = cutoff
        out["closes"] = closes
        if last >= today or (bar_last and bar_last >= today):
            out["why"] = "参数包收盘序列含今日（截止日%s bars末日%s）" % (
                last or "无", bar_last or "无")
            if closes:
                out["series_last"] = closes[-1]
            return out
        if last != prev_day:
            out["why"] = "参数包截止日%s不是上一交易日%s，不能确认序列停在昨收" % (
                last or "无", prev_day)
            if closes:
                out["series_last"] = closes[-1]
            return out
        if bar_last and bar_last != prev_day:
            out["why"] = "参数包指数bars/dates末日%s不是上一交易日%s" % (bar_last, prev_day)
            if closes:
                out["series_last"] = closes[-1]
            return out
        if not closes:
            out["why"] = "行情收盘序列取不到，参数包也无收盘序列"
            return out

    out["cutoff"] = cutoff
    out["closes"] = closes
    series_last = closes[-1]
    out["series_last"] = series_last
    if snap_prev:
        if abs(series_last - snap_prev) > ACCEL_INDEX_PREV_TOL:
            out["why"] = ("快照昨收%.3f与%s序列末日%.3f对不上（截止日%s，允许误差%.2f）"
                          % (snap_prev, src, series_last, cutoff or "无",
                             ACCEL_INDEX_PREV_TOL))
            return out
        out["prev"] = snap_prev
        out["prev_src"] = "快照"
    else:
        out["prev"] = series_last
        out["prev_src"] = "序列"
    if not out["prev"]:
        out["why"] = "缺昨收"
        return out
    out["ok"] = True
    return out


ACCEL_INDEX_GATE_ENABLE = True   # 加速买指数门：站上 MA5，且相对昨收涨不少于 1%


def accel_index_gate(hm):
    """加速买指数门：上证、深证都要站上含当日的 MA5，且相对昨收涨不少于 1%。

    5 日线与策略现用算法相同：m5 = (sum(前4日收盘) + 现价) / 5。
    站上指现价严格高于这条 MA5。MA5 只用停在上一交易日、不含今日的收盘序列。
    行情序列取不到时才用参数包，且须确认 last_data_date 等于上一交易日、
    closes[-1] 与快照昨收一致。对不上、缺上一交易日或序列含今日，该指数门不通过。
    不使用替代指数。不作用于 14:00 常规买。
    ACCEL_INDEX_GATE_ENABLE=False 时本门关闭，加速买不因指数条件跳过下单。
    返回 (ok, reason)。
    """
    if not ACCEL_INDEX_GATE_ENABLE:
        return True, "指数门关闭"
    snaps = get_snaps(["000001.SS", "399001.SZ"])
    fails = []
    for code, name in (("000001.SS", "上证"), ("399001.SZ", "深证")):
        s = snaps.get(code)
        if not s or not snap_is_today(s):
            log.info("[加速买 %s] 指数门 %s：缺行情" % (hm, name))
            fails.append("%s缺行情" % name)
            continue
        px = num(pick(s, ("last_px", "last", "close", "price")))
        if not px:
            log.info("[加速买 %s] 指数门 %s：缺行情" % (hm, name))
            fails.append("%s缺行情" % name)
            continue
        snap_prev = num(pick(s, ("preclose_px", "preclose", "prev_close", "yesterday_close")))
        series = _accel_index_series_ok(code, snap_prev)
        closes = series.get("closes") or []
        cutoff = series.get("cutoff") or "无"
        prev4 = closes[-4:] if len(closes) >= 4 else closes
        prev4_txt = ",".join("%.3f" % x for x in prev4) or "无"
        series_last = series.get("series_last")
        if not series.get("ok"):
            extra = ""
            if snap_prev and series_last is not None:
                extra = " 快照昨收%.3f 序列末日%.3f" % (snap_prev, series_last)
            elif series_last is not None:
                extra = " 序列末日%.3f" % series_last
            log.info("[加速买 %s] 指数门 %s：现价%.3f 序列截止日%s 前4收盘=%s%s → %s，本档不开"
                     % (hm, name, px, cutoff, prev4_txt, extra, series.get("why") or "序列不可靠"))
            fails.append("%s%s" % (name, series.get("why") or "收盘序列不可靠"))
            continue
        prev = series["prev"]
        prev_src = series["prev_src"]
        if len(closes) < 4:
            log.info("[加速买 %s] 指数门 %s：现价%.3f 昨收%.3f(%s) 涨幅%+.2f%% "
                     "序列截止日%s 前4收盘=%s 收盘序列不足4根（现%d）"
                     % (hm, name, px, prev, prev_src, (px / prev - 1.0) * 100.0,
                        cutoff, prev4_txt, len(closes)))
            fails.append("%s收盘序列不足4根" % name)
            continue
        m5 = (sum(closes[-4:]) + px) / 5.0
        ret = px / prev - 1.0
        above = px > m5
        rise_ok = ret + 1e-12 >= 0.01
        log.info("[加速买 %s] 指数门 %s：现价%.3f 昨收%.3f(%s) 涨幅%+.2f%% MA5=%.3f "
                 "序列截止日%s 前4收盘=%s 站上=%s 涨幅够1%%=%s"
                 % (hm, name, px, prev, prev_src, ret * 100.0, m5,
                    cutoff, prev4_txt,
                    "是" if above else "否",
                    "是" if rise_ok else "否"))
        if not above:
            fails.append("%s未站上MA5" % name)
        if not rise_ok:
            fails.append("%s涨幅不足1%%" % name)
    if not fails:
        log.info("[加速买 %s] 指数门通过：上证、深证均站上MA5且涨幅不少于1%%" % hm)
        return True, "指数门通过"
    reason = "；".join(fails)
    log.info("[加速买 %s] 指数门未过，本档不开：%s" % (hm, reason))
    return False, reason


def pick_accel_buy_target(hm):
    """加速买 A：规则C、大涨池、硬门槛与常规买相同；不走深证跌势B / ETF弱阳 / 过热A。

    在已通过硬门槛的候选板块里，先按现有 pick_candidate_stock 条件选股；
    没有任何合格股票时，再买该候选对应 ETF。ETF 涨停买不进则顺延找下一只可开 ETF。
    选出股票或 ETF 即加速买 A 通过；选不出返回 None，加速买 A 不通过。
    返回与 brief_judge 相同结构的结果；不能开仓时返回 None。
    """
    p = STATE.get("params") or {}
    sectors = p.get("sectors") or []
    prev_closes = {c: v.get("prev_close") for c, v in (p.get("stocks") or {}).items()}

    all_codes = []
    for sec in sectors:
        all_codes.extend(sec["codes"])
        if sec.get("etf"):
            all_codes.append(sec["etf"])
    all_codes.extend(["399001.SZ", "000001.SS"])
    all_codes = list(dict.fromkeys(all_codes))
    snaps = get_snaps(all_codes)

    idx_p = p.get("index") or {}
    sz_prev = ((idx_p.get("399001.SZ") or {}).get("closes") or [None])[-1]
    sh_prev = ((idx_p.get("000001.SS") or {}).get("closes") or [None])[-1]
    sz = idx_live_bar("399001.SZ", sz_prev, snaps) or today_index_bar(snaps.get("399001.SZ"), sz_prev)
    sh = idx_live_bar("000001.SS", sh_prev, snaps) or today_index_bar(snaps.get("000001.SS"), sh_prev)
    if not sz or not sh:
        again = get_snaps(["399001.SZ", "000001.SS"])
        sz = sz or idx_live_bar("399001.SZ", sz_prev, again) or today_index_bar(again.get("399001.SZ"), sz_prev)
        sh = sh or idx_live_bar("000001.SS", sh_prev, again) or today_index_bar(again.get("000001.SS"), sh_prev)
    sz_closes = None
    if bool(sz) != bool(sh):
        code, label = ("000001.SS", "上证") if not sh else ("399001.SZ", "深证")
        if _is_live():
            log.info("[加速买选股 %s] %s快照缺失，实盘不用替代指数" % (hm, label))
        else:
            alt_bar, alt, alt_name = index_fallback_bar(code)
            if alt_bar:
                log.info("[加速买选股 %s] %s快照缺失，改用%s（%s）代替，仅用于规则C"
                         % (hm, label, alt_name, alt))
                if code == "000001.SS":
                    sh = alt_bar
                else:
                    sz = alt_bar
                    sz_closes = [r[4] for r in hist_bars_done(alt, HIST_DAYS)]
    rules = market_rules(sh, sz, sz_closes)
    if not sz or not sh:
        miss = "、".join(n for n, b in (("上证", sh), ("深证", sz)) if not b)
        miss_why = ("%s快照缺失，无法判定规则C" % miss) if _is_live() else (
            "%s快照与历史K线均缺失，无法判定规则C" % miss)
        log.info("[加速买 %s] 本档不开：%s" % (hm, miss_why))
        return None
    if rules["c_status"] == "ban":
        log.info("[加速买 %s] 本档不开：规则C倾向" % hm)
        return None

    pool = []
    for sec in sectors:
        sb = sector_bar(sec, snaps, prev_closes)
        if sb and sb["ret"] >= BOARD_RET_MIN:
            item = dict(sb)
            item["name"] = sec["name"]
            item["etf"] = sec.get("etf")
            pool.append(item)
    pool.sort(key=lambda x: -x["mass"])
    if not pool:
        log.info("[加速买 %s] 本档不开：大涨池为空" % hm)
        return None

    passed = []
    fails_all = []
    for cand in pool:
        sec_obj = next(s for s in sectors if s["name"] == cand["name"])
        etf = etf_bar(cand["etf"], snaps, p) if cand.get("etf") else None
        pre_fails, _pre = hard_gate(cand, etf, 1.0)
        if pre_fails:
            fund, fsrc = None, "未取（其余门槛已不过）"
            fails, detail = pre_fails, _pre
        else:
            fund, fsrc = sector_fund_buy(sec_obj, snaps, p)
            fails, detail = hard_gate(cand, etf, fund)
        fund_txt = ("%+.2f亿" % fund) if fund is not None else "当日不可用"
        log.info("[加速买选股 %s] 候选 %s：实体%+.2f%% 上影÷实体%.2f fund%s(%s) ETF%s → %s"
                 % (hm, cand["name"], cand["body"], cand["uob"], fund_txt, fsrc,
                    ("涨幅%+.2f%% 上影÷实体%.2f 量级比%.2f"
                     % (etf["pct"], etf["uob"], detail.get("量级比", 0))) if etf else "缺失",
                    "过" if not fails else "未过（" + "；".join(fails) + "）"))
        if fails:
            fails_all.append((cand["name"], fails))
            continue
        passed.append((cand, etf))

    if not passed:
        log.info("[加速买 %s] 本档不开：硬门槛未过" % hm)
        return None

    for cand, etf in passed:
        pick_stock = pick_candidate_stock(cand, sectors, snaps, p, prev_closes)
        if pick_stock is not None:
            log.info("[加速买 %s] 股票优先：%s → %s（%s）"
                     % (hm, cand["name"], pick_stock["code"], pick_stock.get("reason") or ""))
            return {"decision": "打股",
                    "text": "加速买股票优先（%s）" % (pick_stock.get("reason") or cand["name"]),
                    "why": ["硬门槛过", "C未禁", "加速买优先买股票"],
                    "sector": cand["name"], "target": pick_stock,
                    "ruleC": rules.get("c_status"), "ruleB": rules.get("b_down")}

    etf_limited = []
    for cand, etf in passed:
        if not cand.get("etf"):
            continue
        if etf and is_limit_up(etf.get("pc"), etf["c"], etf["h"], cand["etf"], "",
                               etf.get("up_px")):
            etf_limited.append("%s(%s %+.2f%%)" % (cand["name"], cand["etf"], etf["pct"]))
            log.info("[加速买选股 %s] %s 对应ETF %s 已涨停（%+.2f%%）买不进 → 顺延找下一个可开ETF的板块"
                     % (hm, cand["name"], cand["etf"], etf["pct"]))
            continue
        why_ok = ["硬门槛过", "C未禁", "加速买无合格股票，改买对应ETF"]
        if etf_limited:
            why_ok.append("顺延：前序ETF涨停 " + "、".join(etf_limited))
        log.info("[加速买 %s] 无合格股票，买ETF：%s → %s" % (hm, cand["name"], cand["etf"]))
        return {"decision": "开ETF",
                "text": "加速买无合格股票，改买对应ETF（%s）" % cand["name"],
                "why": why_ok, "sector": cand["name"],
                "target": {"code": cand["etf"], "reason": cand["name"] + " 对应ETF"},
                "ruleC": rules.get("c_status"), "ruleB": rules.get("b_down")}

    if etf_limited:
        log.info("[加速买 %s] 本档不开：可开ETF全部涨停（%s）" % (hm, "、".join(etf_limited)))
        return None
    log.info("[加速买 %s] 本档不开：无合格股票且无可开ETF" % hm)
    return None


def try_accel_buy(context, hm):
    """B 评估和加速买选股先拿本档 L2，再跑旧速判写入 14:00 常规买缓存。

    加速买A：pick_accel_buy_target 选出股票或 ETF 即通过；选不出则本档不买。
    加速买B：仍走 _b_window_ok。A 和 B 都通过才继续。
    旧 brief_judge 只为 14:00 常规买缓存，不决定加速买开不开；须在选股之后写缓存，
    避免超时逐笔先被记成不可用再留给加速买复用。非 14:00 档也仍评估旧速判并写缓存。
    a_pass_slots 只记录旧速判，不参与买卖。a_pass_day 只在买入登记成功后置位。
    """
    # B 窗口每档都要落槽。旧速判也每档评估，但排在 B 和加速买选股之后。
    b_ok, b_detail = eval_b_pass(hm)
    STATE.setdefault("b_pass_slots", []).append((hm, bool(b_ok)))

    skip_why = None
    if ACCEL_BUY_ENABLE:
        if _prior_blocks_accel() and STATE.get("accel_blocked"):
            skip_why = STATE.get("accel_blocked_reason") or "accel_blocked"
        elif STATE.get("day_bought"):
            skip_why = "当日已买"
        elif STATE.get("positions"):
            skip_why = "已有策略持仓"

    res = None
    try:
        # 加速买A 选股先拿本档 L2，不沿用 14:00 旧速判打股结论
        if ACCEL_BUY_ENABLE and skip_why is None:
            res = pick_accel_buy_target(hm)
    finally:
        # 无论选股是否异常、是否禁买/已持仓，都写旧速判缓存和 a_pass_slots
        ainfo = eval_a_executable(hm)
        STATE.setdefault("a_pass_slots", []).append(
            (hm, bool(ainfo.get("ok")), (ainfo.get("res") or {}).get("decision"),
             (ainfo.get("res") or {}).get("sector")))
        log.info("[融合 %s] 14:00常规买旧速判A可执行=%s（%s）| 当前B=%s（%s）（旧速判不是加速买A）" % (
            hm, "Y" if ainfo.get("ok") else "N",
            (ainfo.get("res") or {}).get("decision") or "—",
            "Y" if b_ok else "N", (b_detail or {}).get("why") or ""))

    if not ACCEL_BUY_ENABLE:
        return False
    if skip_why:
        log.info("[加速买 %s] 跳过下单：%s" % (hm, skip_why))
        return False
    accel_a_ok = bool(res and res.get("target"))
    if accel_a_ok:
        accel_kind = "股票" if res.get("decision") == "打股" else "ETF"
        accel_target = "%s %s" % (accel_kind, res["target"].get("code") or "")
    else:
        accel_target = "无"
        res = None
    win_ok, win_why = _b_window_ok()
    log.info("[加速买 %s] 加速买A=%s（标的=%s）| B=%s（%s）" % (
        hm, "Y" if accel_a_ok else "N", accel_target,
        "Y" if win_ok else "N", win_why))
    if not accel_a_ok:
        log.info("[加速买 %s] 本档不买：加速买A未通过（未选出股票或ETF）" % hm)
        return False
    if not win_ok:
        log.info("[加速买 %s] 本档不买：加速买B未通过（%s）" % (hm, win_why))
        return False

    if hm >= "14:00":
        hold = early_gate_block(hm)
        if hold:
            log.info("[加速买 %s] 跳过下单：%s" % (hm, hold))
            return False

    gate_ok, gate_why = accel_index_gate(hm)
    if not gate_ok:
        log.info("[加速买 %s] 跳过下单：指数门未过（%s）" % (hm, gate_why))
        return False

    block = buy_block_reason(context, res["target"]["code"], res.get("sector"))
    if block:
        log.info("[加速买 %s] 放弃：%s" % (hm, block))
        return False

    log.info("[加速买 %s] ★ 触发 | 加速买A=Y 标的=%s | %s | %s" % (
        hm, accel_target, win_why, res.get("text")))
    pct = POSITION_PCT_ETF if res["decision"] == "开ETF" else POSITION_PCT_STOCK
    code = res["target"]["code"]
    price = try_buy(code, pct, "加速买|" + str(res.get("text") or ""), hm, context)
    simulated = False
    if not price and not TRADE_ENABLE:
        s = get_snaps([code]).get(code) or {}
        price = num(pick(s, ("last_px", "last", "close", "price")))
        simulated = True
    if price and price > 0:
        kind = "etf" if res["decision"] == "开ETF" else "stock"
        sec = next((x for x in ((STATE.get("params") or {}).get("sectors") or [])
                    if x["name"] == res.get("sector")), None)
        register_buy(code, kind, price, sector=res.get("sector"),
                     etf=(code if kind == "etf" else (sec or {}).get("etf")),
                     simulated=simulated)
        STATE["day_bought"] = True
        _mark_a_bought()
        return True
    return False


def run_regular_buy(context, hm):
    if _prior_blocks_regular() and STATE.get("buy_blocked"):
        log.info("[常规买 %s] 跳过：%s" % (hm, STATE.get("buy_blocked_reason") or "buy_blocked"))
        return
    if STATE.get("day_bought"):
        log.info("[常规买 %s] 跳过：今日已成交/登记" % hm)
        return
    if STATE.get("positions"):
        log.info("[常规买 %s] 跳过：已有策略持仓" % hm)
        return
    before = set((STATE.get("positions") or {}).keys())
    # 复用当档 A 缓存，避免 14:00 再全量拉一遍 L2；无缓存（如 BUY_TIME=14:45）则重算
    cached = (STATE.get("a_exec_cache") or {}).get(hm)
    hold = early_gate_block(hm)
    if hold:
        if cached is None:
            run_buy(context, hm, hold)
        else:
            log.info("[常规买 %s] 不开仓：%s（速判结论仅作记录：%s）"
                     % (hm, hold, (cached.get("res") or {}).get("decision") or "无"))
        return
    if cached is not None:
        if not (cached.get("ok") and cached.get("res")):
            log.info("[常规买 %s] 当档A不可执行，跳过" % hm)
            return
        res = cached["res"]
        block = buy_block_reason(context, res["target"]["code"], res.get("sector"))
        if block:
            log.info("[常规买 %s] 放弃：%s" % (hm, block))
            return
        pct = POSITION_PCT_ETF if res["decision"] == "开ETF" else POSITION_PCT_STOCK
        code = res["target"]["code"]
        price = try_buy(code, pct, res.get("text") or "常规买", hm, context)
        simulated = False
        if not price and not TRADE_ENABLE:
            s = get_snaps([code]).get(code) or {}
            price = num(pick(s, ("last_px", "last", "close", "price")))
            simulated = True
        if price and price > 0:
            kind = "etf" if res["decision"] == "开ETF" else "stock"
            sec = next((x for x in ((STATE.get("params") or {}).get("sectors") or [])
                        if x["name"] == res.get("sector")), None)
            register_buy(code, kind, price, sector=res.get("sector"),
                         etf=(code if kind == "etf" else (sec or {}).get("etf")),
                         simulated=simulated)
            STATE["day_bought"] = True
            _mark_a_bought()
        return
    run_buy(context, hm)
    after = set((STATE.get("positions") or {}).keys())
    if after - before:
        STATE["day_bought"] = True
        _mark_a_bought()


def _reason_allows_rebuy(reason):
    text = str(reason or "")
    for d in REBUY_REASON_DENY:
        if d and d in text:
            return False
    for a in REBUY_REASON_ALLOW:
        if a and a in text:
            return True
    return False


def _body_mid_from_ohlc(o, c):
    try:
        o = float(o)
        c = float(c)
    except Exception:
        return None, False
    if o <= 0 or c <= 0:
        return None, False
    return (o + c) / 2.0, (c > o)


def _daily_ohlc(code, day):
    """取指定交易日 O/C。日期在 index/_dt，不要把 date 当 get_history 字段（会空返回）。"""
    day = _day_key(day)
    if not day:
        return None
    try:
        if code in ("000001.SS", "399001.SZ"):
            rows = hist_rows(code, 20, "1d", ("open", "close"))
        else:
            rows = hist_rows_adj(code, 20, ("open", "close"))
    except Exception:
        rows = None
    for r in (rows or []):
        rd = _day_key(_row_day(r) or "")
        if rd == day:
            o = num(pick(r, ("open", "open_px", "o")))
            c = num(pick(r, ("close", "close_px", "c")))
            if o and c:
                return o, c
    # 兜底：参数包指数 bars = [date, o, h, l, c]
    p = STATE.get("params") or {}
    idx = (p.get("index") or {}).get(code) or {}
    for b in (idx.get("bars") or []):
        if not b or len(b) < 5:
            continue
        if _day_key(b[0]) == day:
            o, c = fnum(b[1]), fnum(b[4])
            if o > 0 and c > 0:
                return o, c
    return None


def note_sell_for_rebuy(code, qty, reason, pos_meta=None, full_exit=False):
    if not code:
        return
    STATE.setdefault("sold_qty_today", {})
    STATE.setdefault("sold_reason_today", {})
    STATE.setdefault("rebuy_meta", {})
    q = float(qty or 0)
    if q > 0:
        STATE["sold_qty_today"][code] = float(STATE["sold_qty_today"].get(code) or 0) + q
    STATE["sold_reason_today"][code] = str(reason or "")
    if pos_meta:
        sector = (pos_meta.get("sector") or pos_meta.get("name")
                  or _sector_name_for_code(code, pos_meta.get("etf")))
        STATE["rebuy_meta"][code] = {
            "open_date": pos_meta.get("open_date"),
            "kind": pos_meta.get("kind"),
            "sector": sector,
            "name": pos_meta.get("name") or sector,
            "etf": pos_meta.get("etf"),
            "entry_px": pos_meta.get("entry_px"),
        }
    if not full_exit:
        return
    try:
        obs_continue_after_sell(code, sector=(pos_meta or {}).get("sector") if pos_meta else None,
                                sell_reason=str(reason or ""))
    except Exception as e:
        log.info("[接回观察] 卖出后继续观察失败：%s" % e)
    save_intraday_state()


def try_half_rebuy(context, hm="14:50"):
    if not HALF_REBUY_ENABLE or STATE.get("half_rebuy_done"):
        return False
    sold_map = STATE.get("sold_qty_today") or {}
    reason_map = STATE.get("sold_reason_today") or {}
    if not sold_map:
        log.info("[接回 %s] 跳过：今日无卖出成交记录" % hm)
        return False

    if HALF_REBUY_REQUIRE_FLAT:
        if STATE.get("positions"):
            log.info("[接回 %s] 跳过：台账仍有持仓" % hm)
            STATE["half_rebuy_retry_flat"] = True
            save_intraday_state()
            return False
        for code in list(sold_map.keys()):
            amt = held_amount(context, code)
            if amt is not None and amt > 0:
                log.info("[接回 %s] 跳过：%s 仍持有 %.0f" % (hm, code, amt))
                STATE["half_rebuy_retry_flat"] = True
                save_intraday_state()
                return False

    # 只在卖因允许接回的标的里选卖出量最大的一只，避免尾盘另一笔禁接回卖出把打股接回挡掉
    eligible = [c for c in sold_map.keys()
                if _reason_allows_rebuy(reason_map.get(c) or "")]
    if not eligible:
        code0 = max(sold_map.keys(), key=lambda c: sold_map.get(c) or 0)
        log.info("[接回 %s] 跳过：卖因不在白名单（%s）"
                 % (hm, reason_map.get(code0) or "空"))
        return False
    code = max(eligible, key=lambda c: sold_map.get(c) or 0)
    sold_qty = float(sold_map.get(code) or 0)
    reason = reason_map.get(code) or ""

    meta = (STATE.get("rebuy_meta") or {}).get(code) or {}
    open_date = str(meta.get("open_date") or "")
    kind = meta.get("kind") or holding_kind(code)
    p0 = STATE.get("params") or {}
    uni = buy_universe_block_reason(code, set((p0.get("etf") or {}).keys()))
    if uni:
        log.info("[接回 %s] 跳过：%s" % (hm, uni))
        return False
    etf = meta.get("etf")
    sector = (meta.get("sector") or meta.get("name")
              or _sector_name_for_code(code, etf))
    entry_px = fnum(meta.get("entry_px"))

    if HALF_REBUY_ONLY_NEXT_DAY:
        if not open_date:
            log.info("[接回 %s] 跳过：缺少原开仓日" % hm)
            return False
        open_date = _day_key(open_date)
        days = held_trade_days(open_date, STATE.get("params") or {})
        nd = _day_key(next_trade_day(open_date, STATE.get("params") or {}) or "")
        ok_next = (nd and nd == today_str()) or (days == 1)
        if not ok_next:
            log.info("[接回 %s] 跳过：非买入次日（open=%s nd=%s days=%s）"
                     % (hm, open_date, nd or "—", days))
            return False

    snaps = get_snaps([code, "000001.SS", "399001.SZ"])
    for leg_code, lab in (("000001.SS", "上证"), ("399001.SZ", "深证"), (code, "标的")):
        oc = _daily_ohlc(leg_code, _day_key(open_date)) if HALF_REBUY_MID_FROM_HISTORY else None
        if not oc:
            log.info("[接回 %s] 跳过：取%s(%s)买入日K失败" % (hm, lab, leg_code))
            return False
        mid, yang = _body_mid_from_ohlc(oc[0], oc[1])
        if not yang or mid is None:
            log.info("[接回 %s] 跳过：%s买入日非阳" % (hm, lab))
            return False
        b = bar_from_snap(snaps.get(leg_code), oc[1])
        px = b.get("c") if b else num(pick(snaps.get(leg_code) or {}, ("last_px", "last", "close", "price")))
        if not px or px <= mid:
            log.info("[接回 %s] 跳过：%s现价%s未高于中位%.4f" % (hm, lab, px, mid))
            return False
        log.info("[接回 %s] %s 现价%.4f > 中位%.4f" % (hm, lab, px, mid))

    qty = int(sold_qty // 2)
    raw = str(code).upper()
    bare = raw.split(".")[0][-6:]
    if bare.startswith("688"):
        # 科创板：单笔 ≥200，1 股递增
        if qty < 200:
            log.info("[接回 %s] 跳过：科创板半仓不足200（卖出%.0f）" % (hm, sold_qty))
            return False
    elif raw.endswith(".BJ") or bare.startswith(BJ_PREFIX):
        if qty < 100:
            log.info("[接回 %s] 跳过：北交所半仓不足100（卖出%.0f）" % (hm, sold_qty))
            return False
    else:
        qty = (qty // 100) * 100
        if qty < 100:
            log.info("[接回 %s] 跳过：半仓取整为0（卖出%.0f）" % (hm, sold_qty))
            return False

    s = snaps.get(code) or {}
    px = num(pick(s, ("last_px", "last", "close", "price")))
    if not px or px <= 0:
        log.info("[接回 %s] 跳过：无现价" % hm)
        return False
    b_now = bar_from_snap(s)
    if b_now:
        nm = ((STATE.get("params") or {}).get("stocks") or {}).get(code) or {}
        nm = nm.get("name") or ""
        if is_limit_up(b_now["pc"], b_now["c"], b_now["h"], code, nm, b_now.get("up_px")):
            log.info("[接回 %s] 跳过：%s 当日 %+.2f%% 已触及涨停，买不进"
                     % (hm, code, b_now["ret"]))
            return False

    log.info("[接回 %s] ★ 接回 %s 数量%d（卖出%.0f的1/2）原因=%s" % (hm, code, qty, sold_qty, reason))

    def _finalize_pos():
        pos = (STATE.get("positions") or {}).get(code) or {}
        is_stock = (kind == "stock" or pos.get("kind") == "stock")
        if is_stock:
            # 打股：保留原开仓日；exit_date=接回次日（=原D+2）
            pos["kind"] = "stock"
            pos["open_date"] = open_date or pos.get("open_date")
            pos["exit_date"] = next_trade_day(today_str(), STATE.get("params") or {})
        else:
            # ETF：开仓日改记接回日，次日回落②从接回日起算
            pos["open_date"] = today_str()
            pos["exit_date"] = None
        pos["post_rebuy_grace"] = True
        pos["rebought_half"] = True
        pos["rebuy_day"] = today_str()
        if entry_px:
            pos["entry_px"] = entry_px
        if sector:
            pos["sector"] = sector
            pos["name"] = sector
        STATE["positions"][code] = pos
        save_ledger()
        log.info("[持仓台账] 接回后 %s 板块 %s 开仓价 %.4f 开仓日 %s 必卖日 %s"
                 % (code, pos.get("sector") or pos.get("name") or "未映射",
                    fnum(pos.get("entry_px")), pos.get("open_date") or "—",
                    pos.get("exit_date") or "—"))

    if not TRADE_ENABLE:
        log.info("[接回·模拟] %s 买 %d @%.4f" % (code, qty, px * (1 + BUY_BUFFER)))
        register_buy(code, kind or "stock", entry_px or px, sector=sector, etf=etf, simulated=True)
        _finalize_pos()
        try:
            # 观察买入日用原开仓日；ETF 台账开仓日可以改成接回日，观察不跟
            obs_restore_after_rebuy(code, open_date)
        except Exception as e:
            log.info("[接回观察] 接回后恢复观察持仓失败：%s" % e)
        STATE["half_rebuy_done"] = True
        STATE["half_rebuy_retry_flat"] = False
        save_intraday_state()
        return True
    try:
        if STATE.get("orders", 0) >= MAX_ORDERS_PER_DAY:
            log.info("[接回 %s] 跳过：已达单日上限 %d 次" % (hm, MAX_ORDERS_PER_DAY))
            return False
        limit_px = clamp_limit_px(code, round_limit_px(code, px * (1 + BUY_BUFFER), side="buy"), s)
        pf = getattr(context, "portfolio", None) if context is not None else None
        if pf is None:
            pf = getattr(g, "portfolio", None)
        cash = fnum(getattr(pf, "cash", 0)) if pf is not None else 0.0
        need = float(qty) * float(limit_px or 0)
        if not limit_px or need <= 0 or cash + 1e-6 < need:
            log.info("[接回 %s] 跳过：可用资金不足（现金%.0f，接回约需%.0f）" % (hm, cash, need))
            return False
        oid = order(code, qty, limit_price=limit_px)
        if not oid:
            log.error("[接回] %s 委托创建失败（order 未返回订单号），不登记台账" % code)
            return False
        STATE.setdefault("buy_oids", {})[code] = oid
        STATE["orders"] = STATE.get("orders", 0) + 1
        try:
            g.orders = STATE["orders"]
        except Exception:
            pass
        register_buy(code, kind or "stock", entry_px or px, sector=sector, etf=etf, simulated=False)
        _finalize_pos()
        pos = (STATE.get("positions") or {}).get(code)
        if pos is not None:
            pos["buy_oid"] = str(oid)
            pos["rebuy_hm"] = str(hm)
            save_ledger()
        try:
            obs_restore_after_rebuy(code, open_date)
        except Exception as e:
            log.info("[接回观察] 接回后恢复观察持仓失败：%s" % e)
        STATE["half_rebuy_done"] = True
        STATE["half_rebuy_retry_flat"] = False
        save_intraday_state()
        log.info("[接回] 已报买 %s %d 限价%.4f 订单号=%s" % (code, qty, limit_px, oid))
        return True
    except Exception as e:
        log.error("[接回] 下单失败：%s" % e)
        return False


def cleanup_unfilled_rebuy(context, hm="14:51"):
    """14:50 之后清理未成交接回：撤单，券商持仓为 0 则移出台账。已成交的不撤。"""
    if not TRADE_ENABLE:
        return
    today = today_str()
    pos_map = STATE.get("positions") or {}
    changed = False
    for code, pos in list(pos_map.items()):
        if not (pos.get("rebought_half") and str(pos.get("rebuy_day") or "") == today):
            continue
        if str(pos.get("rebuy_hm") or "") == str(hm):
            continue            # 本分钟刚报的接回，先给成交机会
        amt = held_amount(context, code)
        if amt is None:
            continue
        if amt > 0:
            continue            # 已成交，不当成未成交
        oid = pos.get("buy_oid")
        o = _order_info(oid) if oid else None
        if _order_filled(o) > 0:
            continue            # 订单已成，持仓可能尚未回写
        if oid and _order_live(o):
            try:
                cancel_order(o)
                log.info("[接回 %s] %s 接回买单未成交，已撤单" % (hm, code))
            except Exception as e:
                log.error("[接回 %s] 撤销 %s 未成交接回失败：%s" % (hm, code, e))
                continue
        pos_map.pop(code, None)
        _after_ledger_removed(code, unfilled=True)
        changed = True
        log.info("[持仓台账 %s] %s 接回未成交，移出台账" % (hm, code))
    if changed:
        save_ledger()
        save_intraday_state()


def retry_half_rebuy_after_flat(context, hm):
    """14:50 因未空仓跳过后，尾盘卖成并确认空仓时再接回一次。"""
    if not HALF_REBUY_ENABLE or STATE.get("half_rebuy_done"):
        return False
    if not STATE.get("half_rebuy_retry_flat"):
        return False
    if not _guard():
        log.info("[接回 %s] 跳过：参数包未就绪或已过期，不新开接回" % hm)
        return False
    return try_half_rebuy(context, hm)


def task_fusion_slot(context):
    dt = getattr(context, "current_dt", None)
    hm = "%02d:%02d" % (dt.hour, dt.minute) if dt is not None else ""
    _run_task(_task_fusion_slot, context, hm)


def _task_fusion_slot(context):
    _sync_sim_day(context)
    dt = getattr(context, "current_dt", None)
    if dt is None:
        return
    hm = "%02d:%02d" % (dt.hour, dt.minute)
    _safe_step(hm, "跨日重置", _roll_trading_day)
    _safe_step(hm, "行情自建", ensure_market_params)
    if not _once("F" + hm):
        return
    _safe_step(hm, "L2 准备", ensure_l2, hm)
    _safe_exit_check(context, hm, False)
    if not _guard():
        return
    if hm == "14:00":
        record_early_gate()
    _safe_step(hm, "加速买", try_accel_buy, context, hm)
    if hm == BUY_TIME:
        run_regular_buy(context, hm)
    try:
        obs_tick_15m(context, hm)
    except Exception as e:
        if not STATE.get("_obs_tick_warned"):
            STATE["_obs_tick_warned"] = True
            log.info("[接回观察] 15分钟节拍异常：%s" % e)


def initialize(context):
    g.params = None
    g.orders = 0
    g.done = []
    g.portfolio = getattr(context, "portfolio", None)   # try_sell 回退取资金用
    STATE["params"] = None
    STATE["orders"] = 0
    STATE["positions"] = {}
    STATE["exit_signaled"] = {}
    STATE["no_rebuy"] = {}
    STATE["ledger_warned"] = False
    STATE["board_map"] = None
    STATE["bt_fresh_state"] = False
    STATE["a_pass_hist_mem"] = {}
    STATE["need_market_rebuild"] = False
    STATE["hist_blocked"] = False
    STATE["hist_block_logged"] = False
    STATE["fund_mode"] = "pending"
    STATE["l2_api_missing"] = False
    STATE["l2_cache"] = {}
    STATE["l2_shadow"] = {}
    STATE["l2_broken"] = {}
    STATE["l2_acc"] = {}
    STATE["l2_dir"] = None
    STATE["l2_task_busy"] = False
    STATE["l2_deadline"] = None
    STATE["startup_pending"] = True
    STATE["l2_fields"] = {}
    STATE["fund_src"] = None
    STATE["sim_day"] = ""
    _sync_sim_day(context)
    STATE["orders_day"] = today_str()

    try:
        freq = str(get_frequency() or "").lower()
        if freq and "min" not in freq:
            log.error("[启动] !! 当前运行频率为 %s，分钟盯盘卖出和 L2 逐笔预拉不会执行。"
                      "请把策略改为分钟频率" % freq)
    except NameError:
        pass
    except Exception as e:
        log.info("[启动] 读取运行频率失败：%s" % e)

    STATE["in_init"] = True
    try:
        p, src = bootstrap_params()
        STATE["params"] = p
        g.params = p
        cnt = p.get("counts") or {}
        log.info("[启动] 参数包就绪（%s）：数据截止 %s，板块 %d / 个股 %d / ETF %d"
                 % (src, p.get("last_data_date"),
                    cnt.get("sectors", len(p.get("sectors") or [])),
                    len(p.get("stocks") or {}),
                    cnt.get("etf", len(p.get("etf") or {}))))
        pool = p.get("pool") or {}
        if pool:
            log.info("[启动] 股票池：%s，%d 板块 / %d 只，指纹 %s"
                     % (pool.get("source") or "?", pool.get("sectors", 0),
                        pool.get("stocks", 0), pool.get("sha1") or "?"))
            if pool.get("dropped_no_quote"):
                log.info("[启动] !! 无行情未纳入 %d 只：%s"
                         % (len(pool["dropped_no_quote"]),
                            "、".join(pool["dropped_no_quote"][:8])))
        eq_n = sum(1 for s in (p.get("sectors") or []) if s.get("eq_closes"))
        log.info("[启动] 板等权 MA20 序列：%d/%d 个板块"
                 % (eq_n, len(p.get("sectors") or [])))
        if eq_n <= 0:
            log.error("[启动] !! 板等权 MA20 全空 → 过热A板侧失效。"
                      "请上传含 eq_closes 的 daily_params；盘中将再试 board_map+get_history")
    except Exception as e:
        log.error("[启动] 读取/自建参数失败：%s" % e)
        log.error("[启动] 请上传 board_map.json（推荐）或 daily_params.json 到研究根目录")
        if STATE.get("board_map"):
            log.error("[启动] 仍挂定时任务：盘中将尝试 board_map+get_history 自建参数包")
        else:
            log.error("[启动] 仍挂定时任务：今日不开仓，但持仓台账照常判卖（打股到期必清）")
    STATE["in_init"] = False

    # 回测：丢掉上一轮研究目录残留，避免重跑仍显示旧持仓、当日已买
    # 实盘/模拟盘：先读研究环境台账；券商持仓的收入放到 before_trading_start
    if not _backtest_discard_prior_research():
        STATE["positions"] = load_ledger()
        try:
            load_obs_state()
        except Exception as e:
            log.info("[接回观察] 读回观察状态失败：%s" % e)
        try:
            load_intraday_state()
        except Exception as e:
            log.info("[启动] 读回盘中状态失败：%s" % e)
    _set_universe()

    for _hhmm in FUSION_SCHEDULE_HHMM:
        run_daily(context, task_fusion_slot, time=_hhmm)
    run_daily(context, task_1445, time="14:45")
    run_daily(context, task_1450, time=HALF_REBUY_TIME)
    _refresh_day_bought()
    if TRADE_ENABLE:
        log.info("[启动·融合] ★ TRADE_ENABLE=True → 会向券商真实下单")
    else:
        log.info("[启动·融合] ★ TRADE_ENABLE=False → 纸上模拟：买卖只打[下单·模拟]/[卖出·模拟]/[接回·模拟]，不真实下单")
    log.info("[启动·融合] 5分钟档%d个（%s→%s）加速=%s 常规=%s 接回=%s@%s PRIOR禁加速=%s 禁常规=%s"
             % (len(FUSION_SCHEDULE_HHMM), FUSION_SCHEDULE_HHMM[0], FUSION_SCHEDULE_HHMM[-1],
                ACCEL_BUY_ENABLE, BUY_TIME, HALF_REBUY_ENABLE, HALF_REBUY_TIME,
                _prior_blocks_accel(), _prior_blocks_regular()))


def _set_universe():
    codes = []
    p_now = STATE.get("params") or {}
    secs = p_now.get("sectors") or []
    if not secs and STATE.get("board_map"):
        secs = (STATE["board_map"].get("sectors") or [])
    for sec in secs:
        codes.extend(sec.get("codes") or [])
        for m in (sec.get("members") or []):
            if isinstance(m, dict) and m.get("code") and not (EXCLUDE_BJ and is_bj_code(m["code"])):
                codes.append(m["code"])
        if sec.get("etf"):
            codes.append(sec["etf"])
    codes.extend(list((STATE.get("positions") or {}).keys()))
    codes.extend(["399001.SZ", "000001.SS"])
    codes.extend(v[0] for v in INDEX_FALLBACK.values())
    try:
        set_universe(list(dict.fromkeys(codes)))
        log.info("[启动] universe %d 只" % len(set(codes)))
    except Exception as e:
        log.info("[启动] set_universe 失败（不影响显式取数）：%s" % e)


def _startup_checks(context):
    """initialize 里不能用的接口（交易日历、逐笔）放到这里检查，每次启动只做一次。"""
    if not STATE.get("startup_pending"):
        return
    STATE["startup_pending"] = False
    _sync_sim_day(context)

    # 回测：逐笔接口即使存在也视为不可用。实盘盘前常无逐笔；空返回 → pending，盘中 ensure_l2 再探
    probe_l2("启动")

    # 券商里台账没有的持仓（含手工买入）全部收进来，一律按策略规则判卖；
    # 收入行的开仓日/信号次数为近似值
    n_adopt = adopt_broker_positions(context)
    if n_adopt and STATE.get("ledger_state") != "ok":
        log.error("[启动] !! 持仓台账读不到，已用券商真实持仓重建 %d 笔；"
                  "开仓日/买入信号次数为近似值" % n_adopt)
    if STATE["positions"]:
        # 登记用的是委托限价，未必等于真实成交价 → 用券商成本价校正
        try:
            pf = getattr(context, "portfolio", None)
            real = getattr(pf, "positions", None) or {}
            corrected = False
            for code, pos in STATE["positions"].items():
                rp = _broker_pos(real, code)
                if not rp:
                    continue
                cp = fnum(getattr(rp, "cost_basis", None)
                          or getattr(rp, "avg_cost", None) or 0)
                if cp > 0 and abs(cp - fnum(pos.get("entry_px"))) > 1e-6:
                    log.info("[持仓台账] %s 开仓价按券商成本价校正 %.4f → %.4f"
                             % (code, fnum(pos.get("entry_px")), cp))
                    pos["entry_px"] = cp
                    corrected = True
            if corrected:
                save_ledger()      # 校正后的成本价必须落盘，重启不丢
        except Exception:
            pass
        log.info("[启动] 持仓台账 %d 笔：%s"
                 % (len(STATE["positions"]), "、".join(list(STATE["positions"])[:8])))
        if n_adopt:
            _set_universe()
    else:
        log.info("[启动] 当前无持仓（卖出栈待命）")
    try:
        _obs_sync_from_ledger()
    except Exception as e:
        log.info("[接回观察] 按台账同步观察失败：%s" % e)

    _roll_trading_day()
    try:
        load_intraday_state()
    except Exception as e:
        log.info("[启动] 读回盘中状态失败：%s" % e)
    _refresh_day_bought()
    try:
        refresh_buy_blocked()
    except Exception as e:
        log.error("[启动·融合] refresh_buy_blocked 失败：%s" % e)
    try:
        _restore_a_bought_today()
    except Exception as e:
        log.error("[启动·融合] 恢复 a_pass_day 失败：%s" % e)


def before_trading_start(context, data=None):
    """盘前准备：启动检查、跨日重载、行情自建、参数包时效检查。"""
    try:
        _sync_sim_day(context)
        _startup_checks(context)
        _roll_trading_day()
        try:
            load_intraday_state()
        except Exception as e:
            log.info("[盘前] 读回盘中状态失败：%s" % e)
        _refresh_day_bought()
        rebuilt = ensure_market_params()
        p = STATE.get("params")
        if p and not rebuilt:
            merge_fund_prev(p)
        if not p:
            log.error("[盘前] !! 参数包未加载，今日不开仓，持仓照常判卖")
            return
        ages = params_age_days(p)
        log.info("[盘前] 参数包数据截止 %s，滞后 %d 个交易日" % (p.get("last_data_date"), ages))
        if ages > STALE_DAYS:
            log.error("[盘前] !! 参数截止已过期 %d 天，今日只打日志不开仓。"
                      "请上传新 daily_params，或等盘中行情自建成功" % ages)
    except Exception as e:
        log.error("[盘前] 准备异常（定时任务会继续处理）：%s" % e)


def _roll_trading_day():
    """跨自然日重置日内状态，并触发新交易日行情自建（策略隔夜不重启也不锁死/过期）。"""
    d = today_str()
    prev_day = STATE.get("orders_day")
    if prev_day == d:
        return
    STATE["orders_day"] = d
    STATE["orders"] = 0
    STATE["rebuild_tries"] = 0
    STATE["l2_cache"] = {}
    STATE["l2_shadow"] = {}
    STATE["l2_broken"] = {}
    STATE["l2_truncated"] = {}
    STATE["l2_failed"] = {}
    STATE["l2_timeout"] = {}
    STATE["l2_prefetch_runs"] = 0
    STATE["l2_acc"] = {}
    STATE["l2_dir"] = None
    STATE["fund_none_warned"] = False
    STATE["exit_signaled"] = {}
    STATE["no_rebuy"] = {}
    STATE["watch_hm"] = None
    STATE["a_pass_slots"] = []
    STATE["b_pass_slots"] = []
    STATE["a_pass_day"] = False
    # 与 initialize 一致：隔夜仍有台账持仓则视为今日不可再开新仓
    STATE["bought_today"] = False
    STATE["day_bought"] = bool(STATE.get("positions"))
    STATE["sold_qty_today"] = {}
    STATE["sold_reason_today"] = {}
    STATE["rebuy_meta"] = {}
    STATE["half_rebuy_done"] = False
    STATE["half_rebuy_retry_flat"] = False
    STATE["early_gate"] = None
    STATE["buy_oids"] = {}
    STATE["b_pass_cache"] = {}
    STATE["a_exec_cache"] = {}
    STATE["obs_last_slot"] = None
    STATE["obs_height_close_done"] = None
    STATE["obs_win_prev"] = {}
    STATE["_bt_l2_pass_logged"] = {}
    try:
        g.orders = 0
        g.early_gate = None
    except Exception:
        pass
    save_intraday_state()
    if prev_day is not None:
        # 策略隔夜常驻：新交易日重读参数文件，再重新拉昨收/均线并合并昨晚落盘的 fund_ratio_yest
        board = load_board_map()
        if board:
            STATE["board_map"] = board
        try:
            p = load_params()
            cur = STATE.get("params")
            newer = (not params_usable(cur) or not STATE.get("board_map")
                     or str(p.get("last_data_date") or "") >= str(cur.get("last_data_date") or ""))
            if params_usable(p) and newer:
                p = merge_fund_prev(p)
                STATE["params"] = p
                try:
                    g.params = p
                except Exception:
                    pass
                log.info("[跨日] %s → %s：已重载 %s（截止 %s）"
                         % (prev_day, d, PARAM_FILE, p.get("last_data_date")))
        except Exception as e:
            if not STATE.get("board_map"):
                log.error("[跨日] 重载 %s 失败：%s" % (PARAM_FILE, e))
        if STATE.get("board_map"):
            STATE["need_market_rebuild"] = True
            log.info("[跨日] %s → %s：已清零订单计数，将重新行情自建参数包"
                     % (prev_day, d))
        # 无论有无 board_map，都要按 a_pass_day 历史重算禁买（否则沿用昨日结论）
        try:
            refresh_buy_blocked()
        except Exception as e:
            log.error("[跨日] refresh_buy_blocked 失败：%s" % e)


def _guard():
    _roll_trading_day()
    p = STATE.get("params")
    if not p:
        log.error("参数包未加载，跳过")
        return False
    if params_age_days(p) > STALE_DAYS:
        log.error("参数包过期 %d 天，跳过（先跑 gen_daily_params.py 并上传）"
                  % params_age_days(p))
        return False
    return True


def _once(hm):
    key = today_str() + hm
    done = list(getattr(g, "done", None) or [])
    # 只保留当日幂等键，避免 g.done 跨日无限涨
    done = [k for k in done if str(k).startswith(today_str())]
    g.done = done
    if key in done:
        log.info("[%s] 今日该时点已执行过，跳过" % hm)
        return False
    done.append(key)
    g.done = done
    return True


def _safe_exit_check(context, hm, eod):
    """卖出栈异常绝不阻断早判/速判主链路；False 下异常也只打 [卖出·模拟] 日志。"""
    try:
        check_exits(context, hm, eod=eod)
    except Exception as e:
        log.error("%s 判定异常（不影响主判定）：%s" % (sell_tag(hm), e))


def _fund_deadline_dt():
    now = datetime.datetime.now()
    h, m, s = [int(x) for x in FUND_YEST_DEADLINE.split(":")]
    return now.replace(hour=h, minute=m, second=s, microsecond=0)


def _l2_budget(hm):
    """本时点逐笔拉取的截止时刻。回测不设限。"""
    if _engine_is_backtest() is True:
        return None
    now = datetime.datetime.now()
    sec = L2_BUY_TASK_SEC if hm == BUY_TIME else L2_TASK_SEC
    end = now + datetime.timedelta(seconds=sec)
    if hm == "14:45":
        end = min(end, max(_fund_deadline_dt(), now + datetime.timedelta(seconds=10)))
    return end


def _run_task(fn, context, hm):
    """定时任务执行期间暂停 handle_data 的逐笔预拉，并限制本任务的逐笔耗时。"""
    STATE["slot_hm"] = hm
    STATE["l2_task_busy"] = True
    STATE["l2_deadline"] = _l2_budget(hm)
    try:
        _safe_step(hm, "启动检查", _startup_checks, context)
        return fn(context)
    except Exception as e:
        log.error("[%s] 定时任务异常（策略继续运行）：%s: %s" % (hm, type(e).__name__, e))
    finally:
        STATE["l2_deadline"] = None
        STATE["l2_task_busy"] = False


def _safe_step(hm, label, fn, *args):
    """执行一个步骤，出错只记日志，不中断后续步骤。"""
    try:
        return fn(*args)
    except Exception as e:
        log.error("[%s] %s异常：%s: %s" % (hm, label, type(e).__name__, e))
        return None


def _prepare_task(hm):
    _safe_step(hm, "跨日重置", _roll_trading_day)
    _safe_step(hm, "行情自建", ensure_market_params)
    _safe_step(hm, "L2 准备", ensure_l2, hm)


def task_1030(context):
    _run_task(_task_1030, context, "10:30")


def _task_1030(context):
    _prepare_task("10:30")
    if not _once("10:30"):
        return
    # 卖出不依赖参数包是否过期（打股必清 / 止盈）；早判仍走 _guard
    _safe_exit_check(context, "10:30", False)
    if _guard():
        early_judge("10:30")


def task_1130(context):
    _run_task(_task_1130, context, "11:30")


def _task_1130(context):
    _prepare_task("11:30")
    if not _once("11:30"):
        return
    _safe_exit_check(context, "11:30", False)
    if _guard():
        early_judge("11:30")


def task_1400(context):
    _run_task(_task_1400, context, "14:00")


def _task_1400(context):
    _prepare_task("14:00")
    if not _once("14:00"):
        return
    _safe_exit_check(context, "14:00", False)
    if _guard():
        record_early_gate()
        if BUY_TIME == "14:00":
            run_buy(context, "14:00", early_gate_block("14:00"))


def record_early_gate():
    """跑 14:00 早判并记下过闸结果。"""
    STATE["early_gate_raw"] = None
    try:
        res = early_judge("14:00")
    except Exception as e:
        raw = STATE.get("early_gate_raw")
        # 过闸结果已经算出时沿用；还没算出才跳过早判
        res = {"gate": raw[2]} if raw and raw[:2] == (today_str(), "14:00") else None
        log.error("[早判 14:00] 异常：%s" % e)
    passed = bool(res.get("gate")) if res else None
    STATE["early_gate"] = (today_str(), passed)
    try:
        g.early_gate = (today_str(), passed)
    except Exception:
        pass
    save_intraday_state()
    return passed


def early_gate_block(hm):
    """14:00 早判未过闸 → 返回不开仓原因；过闸或早判无法得出结果 → None。"""
    if not BUY_REQUIRE_EARLY_GATE:
        return None
    today = today_str()
    rec = STATE.get("early_gate")
    if not rec or rec[0] != today:
        rec = getattr(g, "early_gate", None)
    passed = rec[1] if rec and rec[0] == today else None
    if passed is None:
        log.info("[%s] 14:00 早判未能得出结果，跳过早判，直接按速判决定是否开仓" % hm)
        return None
    if passed:
        return None
    log.info("[%s] 14:00 早判未过闸 → 照常速判并记录结论，但今天不开仓" % hm)
    return "14:00 早判未过闸"


def buy_block_reason(context, code, sector):
    """开仓前拦截：指数范围 / 同板块④不买回 / 已持有 / 当日刚卖。"""
    today = today_str()
    p = STATE.get("params") or {}
    uni = buy_universe_block_reason(code, set((p.get("etf") or {}).keys()))
    if uni:
        return uni
    if sector and (STATE.get("no_rebuy") or {}).get(today + "|" + sector):
        return "板块 %s 今日刚因「%s」卖出，当日不买回" % (sector, RE_ENTRY_TAG)
    if code in (STATE.get("positions") or {}):
        return "%s 已在持仓台账中，不重复加仓" % code
    if STATE["exit_signaled"].get(today + "|" + code):
        return "%s 今日刚卖出，当日不买回" % code
    amt = held_amount(context, code)
    if amt is not None and amt > 0:
        return "%s 券商已持有 %.0f 股/份，不重复加仓" % (code, amt)
    return None


def run_buy(context, hm, hold_reason=None):
    """速判 + 开仓（BUY_TIME 时点执行一次）。速判异常只记日志、不开仓。

    hold_reason 非空时只记录速判结论，不开仓。
    """
    try:
        res = brief_judge()
    except Exception as e:
        log.error("[速判] 异常，今日不开仓：%s" % e)
        return
    if hold_reason:
        log.info("[下单] 不开仓：%s（速判结论仅作记录：%s）"
                 % (hold_reason, (res or {}).get("decision") or "无"))
        return
    block = None
    if res and res.get("decision") in ("开ETF", "打股") and res.get("target"):
        block = buy_block_reason(context, res["target"]["code"], res.get("sector"))
        if block:
            log.info("[下单] 放弃：%s" % block)
    if res and res.get("decision") in ("开ETF", "打股") and res.get("target") and not block:
        pct = POSITION_PCT_ETF if res["decision"] == "开ETF" else POSITION_PCT_STOCK
        code = res["target"]["code"]
        price = try_buy(code, pct, res["text"], hm, context)
        simulated = False
        if not price and not TRADE_ENABLE:
            # 模拟买入也登记台账（任务书 §持仓账本）：用快照现价补开仓价，
            # 让卖出栈次日能在 False 下完整跑一遍，不影响任何买入判定。
            s = get_snaps([code]).get(code) or {}
            price = num(pick(s, ("last_px", "last", "close", "price")))
            simulated = True
        if price and price > 0:
            kind = "etf" if res["decision"] == "开ETF" else "stock"
            sec = next((x for x in ((STATE.get("params") or {}).get("sectors") or [])
                        if x["name"] == res.get("sector")), None)
            register_buy(code, kind, price, sector=res.get("sector"),
                         etf=(code if kind == "etf" else (sec or {}).get("etf")),
                         simulated=simulated)


def task_1445(context):
    _run_task(_task_1445, context, "14:45")


def _task_1445(context):
    """融合：14:45 只做尾盘卖出 + a_pass_day/资金落盘。"""
    _sync_sim_day(context)
    _prepare_task("14:45")
    if not _once("14:45"):
        return
    try:
        cancel_unfilled_buys(context, "14:45")
    except Exception as e:
        log.error("[下单 14:45] 撤销未成交买单异常：%s" % e)
    try:
        check_exits(context, "14:45", eod=True)
    except Exception as e:
        STATE["eod_done"] = today_str()
        log.error("%s 判定异常（不影响主判定）：%s" % (sell_tag("14:45"), e))
    try:
        obs_tick_15m(context, "14:45", force=True)
        obs_close_buy_day_heights()
        obs_roll_sessions_eod()
    except Exception as e:
        log.info("[接回观察] 尾盘梯队/跨日滚动异常：%s" % e)
    if BUY_TIME == "14:45" and _guard():
        run_regular_buy(context, "14:45")
    try:
        p = STATE.get("params") or {}
        codes = list((p.get("stocks") or {}).keys())
        if codes:
            if _engine_is_backtest() is True:
                log.info("[落盘] 回测无 L2，跳过全池 get_individual_transaction")
            else:
                STATE["l2_deadline"] = _fund_deadline_dt()
                # 卖出阶段超时的股票，落盘时再给一次机会
                for ck, why in list((STATE.get("l2_broken") or {}).items()):
                    if why == "paused":
                        STATE["l2_broken"].pop(ck, None)
                        (STATE.get("l2_cache") or {}).pop(ck, None)
                save_fund_yest(get_snaps(codes), p)
    except Exception as e:
        log.error("[落盘] fund_ratio_yest 失败（不影响主判定）：%s" % e)
    try:
        _save_a_pass_day_today()
        log.info("[落盘] a_pass_day=%s（True=今日已买入A）" % bool(STATE.get("a_pass_day")))
    except Exception as e:
        log.error("[落盘] a_pass_day 失败：%s" % e)


def task_1450(context):
    """融合：跟进尾盘卖单 → 清理未成交买单 → 结构接回。"""
    hm = HALF_REBUY_TIME or "14:50"
    _safe_step(hm, "同步交易日", _sync_sim_day, context)
    _safe_step(hm, "启动检查", _startup_checks, context)
    _safe_step(hm, "跨日重置", _roll_trading_day)
    if not _safe_step(hm, "执行记录", _once, hm):
        return
    try:
        resell_pending(context, hm)
    except Exception as e:
        log.error("[卖出 %s] 重挂异常：%s" % (hm, e))
    try:
        before = set((STATE.get("positions") or {}).keys())
        drop_unfilled_buys(context, hm)
        if before - set((STATE.get("positions") or {}).keys()) \
                and STATE.get("a_pass_day") and not _bought_a_today():
            STATE["a_pass_day"] = False
            _save_a_pass_day_today()
            log.info("[落盘] 买单未成交，a_pass_day 改回 False")
    except Exception as e:
        log.error("[持仓台账 %s] 清理未成交买单异常：%s" % (hm, e))
    try:
        if not _guard():
            log.info("[接回 %s] 跳过：参数包未就绪或已过期，不新开接回" % hm)
        else:
            try_half_rebuy(context, hm)
    except Exception as e:
        log.error("[接回 %s] 异常：%s" % (hm, e))


def handle_data(context, data):
    """分钟盯盘：仅卖出侧（打股⑥ + ETF②次日回落2% + ETF③+10%），不开仓、不跑早判。

    交易时段 09:30–11:30、13:00–14:44；每分钟最多一次。14:45 起交给定点尾盘任务。
    卖出检查之后，用剩余时间预拉 L2 逐笔。
    """
    hm = None
    try:
        dt = getattr(context, "current_dt", None)
        if dt is None:
            dt = getattr(getattr(context, "blotter", None), "current_dt", None)
        if dt is None:
            return
        hh, mm = dt.hour, dt.minute
        tval = hh * 100 + mm
        follow_end = int(EOD_FOLLOW_UNTIL.replace(":", ""))
        if 1445 < tval <= follow_end:
            cur = "%02d:%02d" % (hh, mm)
            if STATE.get("watch_hm") != cur:
                STATE["watch_hm"] = cur
                _sync_sim_day(context)
                follow_eod_sells(context, cur)
                try:
                    cleanup_unfilled_rebuy(context, cur)
                except Exception as e:
                    log.error("[接回 %s] 清理未成交接回异常：%s" % (cur, e))
                try:
                    retry_half_rebuy_after_flat(context, cur)
                except Exception as e:
                    log.error("[接回 %s] 尾盘补接回异常：%s" % (cur, e))
            return
        if tval < 930 or tval >= 1445:
            return
        if 1130 < tval < 1300:
            return
        cur = "%02d:%02d" % (hh, mm)
        if STATE.get("watch_hm") == cur:
            return
        STATE["watch_hm"] = hm = cur
        _sync_sim_day(context)
        _startup_checks(context)
        _roll_trading_day()
        STATE["watch_hm"] = hm
        if not (STATE.get("positions") or {}):
            # 策略隔夜常驻时，昨天手工买入的票要在开盘第一分钟就收进台账，不能等 10:30
            adopt_broker_positions(context)
        if STATE.get("positions"):
            _safe_exit_check(context, "盯盘" + hm, eod=False)
        try:
            obs_tick_15m(context, hm)
        except Exception as e:
            if not STATE.get("_obs_tick_warned"):
                STATE["_obs_tick_warned"] = True
                log.info("[接回观察] 15分钟节拍异常：%s" % e)
    except Exception as e:
        try:
            log.error("[卖出·盯盘] 异常：%s" % e)
        except Exception:
            pass
    if hm:
        try:
            l2_prefetch(hm)
        except Exception as e:
            if not STATE.get("l2_prefetch_warned"):
                STATE["l2_prefetch_warned"] = True
                log.error("[资金流] 逐笔预拉异常（不影响判定）：%s" % e)

# ── 融合：包装 try_sell，记账供 14:50 接回 ───────────────────────────────
_ORIG_TRY_SELL = try_sell


def try_sell(code, trigger_px, reason, hm, context=None, replace=False,
             sell_frac=1.0, qty=None):
    want = qty
    pos_meta = None
    try:
        pos_meta = dict((STATE.get("positions") or {}).get(code) or {})
    except Exception:
        pos_meta = None
    qty = 0.0
    held = None
    try:
        held = held_amount(context, code) if TRADE_ENABLE else None
        amt = sellable_amount(context, code)
        if amt is None:
            amt = held_amount(context, code)
        frac = max(0.0, min(1.0, fnum(sell_frac, 1.0)))
        if amt:
            if frac >= 0.999:
                qty = float(amt)
            else:
                qty = float(partial_sell_qty(code, amt, frac) or 0)
                if qty <= 0:
                    qty = float(amt)
        # 观察模式：无券商持仓时用模拟数量，否则 14:50 接回永远没有 sold_qty。
        # 半仓后再清仓时，剩余按「模拟满仓1000 − 已记卖出」计，避免 500+1000 虚增。
        if (not TRADE_ENABLE) and qty <= 0 and pos_meta:
            sim_full = 1000.0
            already = float((STATE.get("sold_qty_today") or {}).get(code) or 0)
            if frac >= 0.999:
                qty = (sim_full - already) if already > 0 else sim_full
                if qty <= 0:
                    qty = sim_full * 0.5
            else:
                qty = sim_full * 0.5
    except Exception:
        qty = 0.0
    ret = _ORIG_TRY_SELL(code, trigger_px, reason, hm, context=context,
                         replace=replace, sell_frac=sell_frac, qty=want)
    try:
        if ret and TRADE_ENABLE:
            sent = (STATE.get("sell_sent") or {}).get(code) or {}
            if fnum(sent.get("sell_qty")) > 0:
                qty = fnum(sent.get("sell_qty"))
            # 追价、被拒后的重挂不能重复累计：总量不超过今天见过的最大持仓
            peak_map = STATE.setdefault("sold_peak_today", {})
            key = today_str() + "|" + code
            if held and held > 0:
                peak = max(float(peak_map.get(key) or 0), float(held))
                peak_map[key] = peak
                already = float((STATE.get("sold_qty_today") or {}).get(code) or 0)
                if already > 0 and (want is not None or fnum(sell_frac, 1.0) < 0.999):
                    return ret      # 半仓重挂或重试，原半仓数量已记过
                qty = max(0.0, min(qty, peak - already))
                if qty <= 0:
                    return ret
            if replace and (pos_meta or {}).get("exit_reason"):
                reason = pos_meta["exit_reason"]
        # qty 在上面已被改成实际卖出数量；整仓退出要看调用方原来的入参。
        # 半仓追价重挂会带 qty、且 sell_frac 仍是默认 1，不能按清仓启动跟踪。
        full_exit = fnum(sell_frac, 1.0) >= 0.999 and want is None
        if ret and qty > 0:
            note_sell_for_rebuy(code, qty, reason, pos_meta, full_exit=full_exit)
        elif ret and pos_meta:
            # 即使数量估不出，也记下卖因与开仓元数据，数量至少记 100 便于观察接回
            note_sell_for_rebuy(code, qty if qty > 0 else 100.0, reason, pos_meta,
                                full_exit=full_exit)
    except Exception as e:
        log.error("[融合] note_sell_for_rebuy 失败：%s" % e)
    return ret
