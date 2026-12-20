"""盘前四步检查表的确定性判读。"""

import math
from typing import Literal

from pydantic import BaseModel

from src.schemas.market import MarketSnapshot, QuoteSnapshot
from src.schemas.reports import DailyReportSchema

ChecklistDirection = Literal["紅", "黑", "中性", "不可得", "不可評估"]
ChecklistOverallBias = Literal["偏紅", "偏黑", "中性", "分歧", "不可評估"]
VIX_ALERT_THRESHOLD = 20.0
VIX_SPIKE_CAUTION_PCT = 10.0
US_DIRECTION_DEADBAND_PCT = 0.15
TX_NIGHT_DEADBAND_PCT = 0.10
STEP3_UNAVAILABLE_VALUE = "08:30 後才有，本報告產出時不可得"


class ChecklistStep(BaseModel):
    step_no: int
    name: str
    value_text: str
    direction: ChecklistDirection
    interpretation: str
    vix_above_20: bool | None = None


class PremarketChecklist(BaseModel):
    steps: list[ChecklistStep]
    overall_bias: ChecklistOverallBias
    tsi_alert_level: str
    tsi_score: int
    tsi_contradiction: bool
    summary_interpretation: str


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def _valid(q: QuoteSnapshot | None) -> bool:
    return bool(q and _finite(q.close) and q.close > 0 and q.source != "unavailable" and q.flag != "DATA_MISSING")


def _us(snapshot: MarketSnapshot) -> ChecklistStep:
    values, changes, missing = [], [], []
    for ticker, label, bucket in (
        ("^GSPC", "S&P 500", snapshot.us_indices), ("^IXIC", "Nasdaq", snapshot.us_indices),
        ("^SOX", "SOX", snapshot.us_indices), ("TSM", "TSM ADR", snapshot.us_tech_bellwethers),
    ):
        q = bucket.get(ticker)
        if _valid(q) and _finite(q.change_pct):
            values.append(f"{label} {q.change_pct:+.2f}%")
            changes.append(q.change_pct)
        else:
            missing.append(ticker)
            values.append(f"{label} 缺資料")
    if missing:
        direction, note = "不可評估", "缺少有效報價：" + "、".join(missing) + "。"
    else:
        up = sum(v >= US_DIRECTION_DEADBAND_PCT for v in changes)
        down = sum(v <= -US_DIRECTION_DEADBAND_PCT for v in changes)
        avg = math.fsum(changes) / 4
        if (up >= 3 and avg > 0) or (up == 2 and down == 0 and avg >= US_DIRECTION_DEADBAND_PCT):
            direction = "紅"
        elif (down >= 3 and avg < 0) or (down == 2 and up == 0 and avg <= -US_DIRECTION_DEADBAND_PCT):
            direction = "黑"
        else:
            direction = "中性"
        note = f"依 ±0.15% 分類，{up} 漲、{down} 跌、{4-up-down} 持平，平均 {avg:+.2f}%。"
    return ChecklistStep(step_no=1, name="美股隔夜漲跌", value_text="｜".join(values),
                         direction=direction, interpretation=note)


def _vix(snapshot: MarketSnapshot) -> ChecklistStep:
    q = snapshot.macro_indicators.get("^VIX")
    step = ChecklistStep(step_no=2, name="VIX 避險情緒門檻（>20）", value_text=">20：不可評估",
                         direction="不可評估", interpretation="缺少有效 VIX 收盤價。")
    if not _valid(q):
        return step
    above = q.close > VIX_ALERT_THRESHOLD
    pct = f"{q.change_pct:+.2f}%，" if _finite(q.change_pct) else ""
    step.vix_above_20 = above
    step.value_text = f"{q.close:.2f}（{pct}>20：{'是' if above else '否'}）"
    if above:
        step.direction, step.interpretation = "黑", "VIX 站上 20，避險情緒升高。"
    elif q.close == VIX_ALERT_THRESHOLD:
        step.direction, step.interpretation = "中性", "VIX 收在門檻 20。"
    elif _finite(q.change_pct) and q.change_pct >= VIX_SPIKE_CAUTION_PCT:
        step.direction, step.interpretation = "中性", "VIX 低於 20，但單日升幅達 10% 以上。"
    else:
        step.direction, step.interpretation = "紅", "VIX 低於避險門檻 20。"
    return step


def _night(snapshot: MarketSnapshot) -> ChecklistStep:
    night = snapshot.tw_market.tx_night
    reason = snapshot.tw_market.tx_night_unavailable_reason or "本次市場快照未取得台指期夜盤資料"
    if not night or not all(_finite(v) for v in (night.close, night.ref_price, night.change, night.change_pct)) or min(night.close, night.ref_price) <= 0:
        return ChecklistStep(step_no=4, name="台指期夜盤紅黑", value_text="N/A", direction="不可評估",
                             interpretation=f"{reason}，不以舊資料填補。")
    close = f"{night.close:,.2f}".rstrip("0").rstrip(".")
    change = f"{night.change:+,.2f}".rstrip("0").rstrip(".")
    value = f"{close} 點（{change} 點 / {night.change_pct:+.2f}%，{night.contract}，{night.as_of_date or '日期缺失'} 夜盤）"
    if night.change_pct >= TX_NIGHT_DEADBAND_PCT:
        direction, note = "紅", "夜盤較參考價上漲至少 0.10%。"
    elif night.change_pct <= -TX_NIGHT_DEADBAND_PCT:
        direction, note = "黑", "夜盤較參考價下跌至少 0.10%。"
    else:
        direction, note = "中性", "夜盤漲跌幅介於 ±0.10% 之內。"
    return ChecklistStep(step_no=4, name="台指期夜盤紅黑", value_text=value, direction=direction, interpretation=note)


def build_premarket_checklist(snapshot: MarketSnapshot, report: DailyReportSchema) -> PremarketChecklist:
    us, vix, night = _us(snapshot), _vix(snapshot), _night(snapshot)
    auction = ChecklistStep(step_no=3, name="台股試撮合漲跌家數", value_text=STEP3_UNAVAILABLE_VALUE,
                            direction="不可得", interpretation="試撮合於 08:30 才開始揭示，本報告預先產出不估算亦不以昨收家數替代，請於盤前自行查核。")
    steps = [us, vix, auction, night]
    prices = {us.direction, night.direction}
    count = sum(s.direction in {"紅", "黑", "中性"} for s in steps)
    if count == 0:
        bias = "不可評估"
    elif {"紅", "黑"} <= prices:
        bias = "分歧"
    elif "黑" in prices:
        bias = "偏黑"
    elif "紅" in prices:
        bias = "分歧" if vix.vix_above_20 else "偏紅"
    else:
        bias = "偏黑" if vix.vix_above_20 else "中性"
    missing = "、".join(s.name for s in steps if s.direction in {"不可得", "不可評估"})
    tsi = f"{report.alert_level}（TSI {report.tsi_score}/100）"
    summary = f"四項中 {count} 項可評估，整體{bias}；缺漏項：{missing}。"
    contradiction = False
    if bias == "偏紅" and report.alert_level in {"L2", "L3", "L4"}:
        trigger = "價格訊號偏紅"
        contradiction = True
    elif (bias == "偏黑" or vix.vix_above_20) and report.alert_level in {"L0", "L1"}:
        trigger = "、".join(label for active, label in (
            (us.direction == "黑", "美股隔夜收黑"), (night.direction == "黑", "台指期夜盤收黑"),
            (vix.vix_above_20, "VIX 站上 20"),
        ) if active)
        contradiction = True
    summary += f"⚠️ 與 TSI 訊號矛盾：{trigger}，TSI 為 {tsi}，兩者口徑分歧不予調和。" if contradiction else f"與 {tsi} 並行參考。"
    return PremarketChecklist(steps=steps, overall_bias=bias, tsi_alert_level=report.alert_level,
                              tsi_score=report.tsi_score, tsi_contradiction=contradiction, summary_interpretation=summary)
