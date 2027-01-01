# -*- coding: utf-8 -*-
"""K线「价托 / 价压 + 缠论中枢 + MACD」标注图生成器（零依赖，Python 3 标准库）

数据：腾讯行情 前复权日K（web.ifzq.gtimg.cn）+ 同一响应里的当日快照字段（qt）
用法：
  python make_chart.py --code 300829 --name 金丹科技 --start 20250601 --count 640 --view 120
  python make_chart.py --code 600519 --out D:/report/茅台.html
  python make_chart.py --code 300829 --from-json bars.json     # 用自有数据（行情接口不可用时）

产出：
  <名称>_价托价压K线图.html    主图（数据内嵌，双击即开，可缩放/拖动/悬停）
  <名称>_缠论N中枢.html        中枢逐个放大页（每个中枢一个独立面板）

结构（从上到下）：
  1. 行情获取：代码归一化 → 拉日K → 修坏日期 → 清洗校验 → 合并快照
  2. 指标：SMA(5/10/20)、EMA、MACD(12,26,9)
  3. 价托 / 价压：三交叉分组 → 取最后三个不同 pair → 水平箱体 → 20日统计
  4. 缠论：包含合并 → 分型 → 笔 → 中枢（含离开/三买三卖）→ 背驰 → 一/二类买卖点
  5. 共振区：中枢 × 托/压带 价格重叠
  6. 渲染：payload 内嵌模板 → 写 HTML → 清理旧中枢页 → 终端摘要
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(HERE, '..', 'assets', 'template.html')
ZS_TPL = os.path.join(HERE, '..', 'assets', 'zs_template.html')

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120 Safari/537.36')


# ================================================================ 1. 行情获取
def norm_code(code):
    """接受 300829 / 300829.SZ / sz300829 / 600519.SH → (sym, disp)"""
    c = code.strip().lower()
    for p in ('sh', 'sz', 'bj'):
        if c.startswith(p):
            c = c[2:]
    for suf in ('.sh', '.sz', '.bj'):
        if c.endswith(suf):
            c = c[:-3]
    c = c.replace('.', '')
    if not (c.isdigit() and len(c) == 6):
        raise SystemExit('代码格式不对：%s（要 6 位数字，如 300829 或 300829.SZ）' % code)
    if c[0] == '6':
        pre, suf = 'sh', 'SH'
    elif c[0] in '03':
        pre, suf = 'sz', 'SZ'
    elif c[0] in '489':
        pre, suf = 'bj', 'BJ'
    else:
        pre, suf = 'sh', 'SH'
    return pre + c, '%s.%s' % (c, suf)


def _valid_date(s):
    """纯整数校验 YYYY-MM-DD（不用 datetime 的 str/isoformat：个别环境日期格式化会吐坏串）"""
    s = str(s)
    if len(s) != 10 or s[4] != '-' or s[7] != '-':
        return False
    try:
        y, m, d = int(s[:4]), int(s[5:7]), int(s[8:10])
    except Exception:
        return False
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return False
    days = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return d <= days


def _fix_dates(bars):
    """腾讯接口偶尔返回坏日期（如 2026-12-04 被写成 2026-12-04）：补回工作日，优先对齐后一根有效日期。"""
    def _iso(dt):
        return '%04d-%02d-%02d' % (dt.year, dt.month, dt.day)

    def _parse(s):
        return date(int(s[:4]), int(s[5:7]), int(s[8:10]))

    n = len(bars)
    i = 0
    while i < n:
        if _valid_date(bars[i]['d']):
            bars[i]['d'] = str(bars[i]['d'])
            i += 1
            continue
        j = i
        while j < n and not _valid_date(bars[j]['d']):
            j += 1
        need = j - i
        prev = _parse(bars[i - 1]['d']) if i > 0 else _parse(bars[j]['d']) - timedelta(days=need * 2)
        nxt = _parse(bars[j]['d']) if j < n else None
        cand = []
        if nxt is not None:
            cur, back = nxt, []
            while len(back) < need:
                cur -= timedelta(days=1)
                if cur.weekday() >= 5:
                    continue
                if cur <= prev:
                    break
                back.append(_iso(cur))
            if len(back) == need:
                cand = list(reversed(back))
        if len(cand) < need:
            cand, cur = [], prev
            while len(cand) < need:
                cur += timedelta(days=1)
                if cur.weekday() >= 5:
                    continue
                cand.append(_iso(cur))
        for k in range(need):
            bars[i + k]['d'] = cand[k]
            print('WARN 修正坏日期 #%d -> %s' % (i + k, cand[k]))
        i = j
    return bars


def _http_get_json(url, tries=3, timeout=20):
    """带重试的 GET JSON（网络抖动时多试两次，避免整天数据拉空）"""
    last = None
    for t in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Referer': 'https://gu.qq.com/'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8', 'ignore'))
        except Exception as e:  # noqa: BLE001
            last = e
            if t < tries - 1:
                time.sleep(1.5 * (t + 1))
    raise RuntimeError('请求失败（重试 %d 次）：%s | %s' % (tries, url[:120], last))


def fetch_tencent(sym, start, end, count=640):
    """腾讯前复权日K + 当日快照。返回 (name, bars, snapshot_or_None)
    - 成交量统一换算为「手」：科创板（sh68x）接口返回「股」→ /100
    - 坏日期在 _fix_dates 里修；日期必须严格递增，否则直接报错
    """
    url = ('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,%s,%s,%d,qfq'
           % (sym, start, end, count))
    raw = _http_get_json(url)
    node = (raw.get('data') or {}).get(sym)
    if not node:
        raise RuntimeError('腾讯接口没返回 %s 的数据：%s' % (sym, str(raw)[:200]))
    rows = node.get('qfqday') or node.get('day') or []
    if not rows:
        raise RuntimeError('%s 日K为空（停牌 / 代码不存在 / 区间不对）' % sym)
    bars = [dict(d=str(r[0]), o=float(r[1]), c=float(r[2]), h=float(r[3]), l=float(r[4]), v=float(r[5]))
            for r in rows]
    _fix_dates(bars)
    for i in range(1, len(bars)):
        if bars[i]['d'] <= bars[i - 1]['d']:
            raise RuntimeError('日K日期乱序：%s -> %s（第 %d 根）' % (bars[i - 1]['d'], bars[i]['d'], i))
    kcb = sym.startswith('sh68')
    if kcb:
        for b in bars:
            b['v'] /= 100.0
    qt = (node.get('qt') or {}).get(sym)
    name = (qt[1] if qt and len(qt) > 1 and qt[1] else '')
    snap = None
    if qt and len(qt) > 35:
        ds = str(qt[30])[:8]
        if len(ds) == 8 and ds.isdigit():
            sd = '%s-%s-%s' % (ds[:4], ds[4:6], ds[6:8])
            try:
                snap = dict(d=sd, o=float(qt[5]), c=float(qt[3]), h=float(qt[33]),
                            l=float(qt[34]), v=float(qt[6]) / (100.0 if kcb else 1.0))
            except (TypeError, ValueError):
                snap = None
    return name, bars, snap


def merge_snapshot(bars, snap):
    """把当日快照并进日K，返回 (bars, 状态)：
    - appended  ：快照日期比最后一根新 → 追加（盘中当日还没进日K）
    - replaced  ：快照日期 == 最后一根 → 用快照覆盖（盘中日K那根可能是半截数据）
    - ignored   ：快照比最后一根旧 / 价格无效（停牌、集合竞价 0 价）→ 不动
    """
    if not snap:
        return bars, 'none'
    if not (snap['c'] > 0 and snap['o'] > 0 and snap['h'] >= snap['l'] > 0):
        return bars, 'ignored(价格无效)'
    if snap['d'] < bars[-1]['d']:
        return bars, 'ignored(快照更旧)'
    if snap['d'] == bars[-1]['d']:
        if bars[-1]['d'] == snap['d']:
            bars[-1] = dict(snap)
        return bars, 'replaced'
    bars.append(dict(snap))
    return bars, 'appended'


def validate_bars(bars):
    """清洗 + 校验：同日去重（保留最后一根）→ 价格必须为正 → 最高/最低夹住开收盘 → 量非负。
    发现最高<开/收 或 最低>开/收 时按开收盘夹紧并告警（行情源偶发脏数据），价格 <=0 直接报错。"""
    by_d = {}
    for b in bars:
        by_d[b['d']] = b
    out = [by_d[k] for k in sorted(by_d)]
    if len(out) != len(bars):
        print('WARN 日K有重复日期，已按日期去重（%d -> %d 根）' % (len(bars), len(out)))
    for i, b in enumerate(out):
        for k in ('o', 'h', 'l', 'c'):
            if not (b[k] > 0):
                raise RuntimeError('第 %d 根 %s 价格异常：%s=%r' % (i, b['d'], k, b[k]))
        hi, lo = max(b['o'], b['c']), min(b['o'], b['c'])
        if b['h'] < hi:
            print('WARN %s 最高 %.2f < 开/收 %.2f，已修正为 %.2f' % (b['d'], b['h'], hi, hi))
            b['h'] = hi
        if b['l'] > lo:
            print('WARN %s 最低 %.2f > 开/收 %.2f，已修正为 %.2f' % (b['d'], b['l'], lo, lo))
            b['l'] = lo
        if b['v'] < 0:
            print('WARN %s 成交量为负，已归零' % b['d'])
            b['v'] = 0.0
    return out


def load_json_bars(path):
    """读入自有数据：[[date,o,h,l,c,v], ...] 或 {"bars":[...]}（o,h,l,c 顺序，量单位=手）"""
    d = json.load(open(path, encoding='utf-8'))
    rows = d['bars'] if isinstance(d, dict) else d
    bars = []
    for r in rows:
        if isinstance(r, dict):
            bars.append(dict(d=str(r['d'] if 'd' in r else r['date']), o=float(r['o']), h=float(r['h']),
                             l=float(r['l']), c=float(r['c']), v=float(r.get('v', r.get('volume', 0)))))
        else:
            bars.append(dict(d=str(r[0]), o=float(r[1]), h=float(r[2]), l=float(r[3]),
                             c=float(r[4]), v=float(r[5])))
    for b in bars:
        if not _valid_date(b['d']):
            raise RuntimeError('本地数据日期不合法：%r' % b['d'])
    bars.sort(key=lambda x: x['d'])
    return bars


# ================================================================ 2. 指标
def sma(vals, k):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= k:
            s -= vals[i - k]
        if i >= k - 1:
            out[i] = s / k
    return out


def ema(vals, k):
    out = []
    a = vals[0]
    for i, v in enumerate(vals):
        a = v if i == 0 else a + (v - a) * (2.0 / (k + 1))
        out.append(a)
    return out


def macd_build(bars):
    """MACD(12,26,9)，A股口径：DIF=EMA12-EMA26，DEA=EMA9(DIF)，柱=(DIF-DEA)*2。
    返回 (dif, dea, hist, crosses)；crosses=[{i,d,kind:'g'金叉|'d'死叉,dif,dea}]"""
    closes = [b['c'] for b in bars]
    dif = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    dea = ema(dif, 9)
    hist = [(a - b) * 2 for a, b in zip(dif, dea)]
    crosses = []
    for i in range(1, len(bars)):
        if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:
            crosses.append(dict(i=i, d=bars[i]['d'], kind='g', dif=round(dif[i], 3), dea=round(dea[i], 3)))
        elif dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]:
            crosses.append(dict(i=i, d=bars[i]['d'], kind='d', dif=round(dif[i], 3), dea=round(dea[i], 3)))
    return dif, dea, hist, crosses


# ================================================================ 3. 价托 / 价压
def detect_crosses(bars, ma5, ma10, ma20, warmup=60):
    """识别 MA5/10/20 两两金叉 / 死叉（前 warmup 根不识别，避开均线起步噪音）"""
    n = len(bars)
    crosses = []
    for i in range(max(warmup, 20), n):
        for a, b, an, bn in ((ma5, ma10, 'MA5', 'MA10'), (ma5, ma20, 'MA5', 'MA20'), (ma10, ma20, 'MA10', 'MA20')):
            if a[i - 1] is None or b[i - 1] is None:
                continue
            if a[i - 1] <= b[i - 1] and a[i] > b[i]:
                crosses.append(dict(i=i, d=bars[i]['d'], kind='up', pair=an + '/' + bn,
                                    price=round((a[i] + b[i]) / 2, 3)))
            elif a[i - 1] >= b[i - 1] and a[i] < b[i]:
                crosses.append(dict(i=i, d=bars[i]['d'], kind='dn', pair=an + '/' + bn,
                                    price=round((a[i] + b[i]) / 2, 3)))
    crosses.sort(key=lambda x: (x['i'], x['pair']))
    return crosses


def group_crosses(crosses, kind, max_gap=20):
    """同向交叉分组：相邻两个交叉相隔 <= max_gap 个交易日，且凑齐三个不同 pair 才算一个形态。
    分组是贪心的：从最早未用的交叉起，按时间往后收，凑齐三对就封口。"""
    ev = [c for c in crosses if c['kind'] == kind]
    used = [False] * len(ev)
    groups = []
    for i in range(len(ev)):
        if used[i]:
            continue
        grp = [ev[i]]
        used[i] = True
        pairs = {ev[i]['pair']}
        for j in range(i + 1, len(ev)):
            if used[j]:
                continue
            if len(pairs) == 3:
                break
            if ev[j]['i'] - grp[-1]['i'] > max_gap:
                break
            grp.append(ev[j])
            used[j] = True
            pairs.add(ev[j]['pair'])
        if len(pairs) == 3:
            groups.append(grp)
    return groups


def build_shapes(bars, ma5, ma10, ma20, tuo_groups, ya_groups):
    """价托 / 价压形态：
    - 同一段里同一 pair 可能反复交叉：只保留每对里最晚的一次（clean），按时间排序后的最后一点 = 完成日 fin
    - 水平箱体：上沿 / 下沿 = 三个交叉价的最高 / 最低；从 fin 向右延伸，直到收盘跌破下沿(托) /
      涨破上沿(压) 或 三线反向排列；没触发就一直延伸到最新一根
    - 20日统计：完成日收盘为基准，之后 20 根里的最大涨 / 最大跌 / 第 20 根收盘涨跌 / 是否被反向打破
    """
    n = len(bars)

    def clean(group):
        chosen, seen = [], set()
        for c in reversed(group):
            if c['pair'] in seen:
                continue
            seen.add(c['pair'])
            chosen.append(c)
            if len(chosen) == 3:
                break
        return sorted(chosen, key=lambda x: x['i'])

    def box_for(kind, pts, fin):
        prices = [p['price'] for p in pts]
        top, bot = max(prices), min(prices)
        end, reason = fin, 'alive'
        for i in range(fin + 1, n):
            a, b, c2 = ma5[i], ma10[i], ma20[i]
            if a is None or b is None or c2 is None:
                continue
            cc = bars[i]['c']
            if kind == 'up':
                if cc < bot:
                    end, reason = i, 'break'
                    break
                if a < b < c2:
                    end, reason = i, 'reverse'
                    break
            else:
                if cc > top:
                    end, reason = i, 'break'
                    break
                if a > b > c2:
                    end, reason = i, 'reverse'
                    break
            end = i
        return dict(top=round(top, 2), bot=round(bot, 2), e=end, reason=reason, end_d=bars[end]['d'])

    shapes = []
    for kind, label, groups in (('up', '价托', tuo_groups), ('dn', '价压', ya_groups)):
        for grp in groups:
            pts = clean(grp)
            if len(pts) < 3:
                continue
            fin = pts[-1]['i']
            base = bars[fin]['c']
            win = list(range(fin + 1, min(fin + 21, n)))
            hi = max((bars[i]['h'] for i in win), default=base)
            lo = min((bars[i]['l'] for i in win), default=base)
            endc = bars[min(fin + 20, n - 1)]['c']
            # 20 日内三线是否反向排列（KPI 里「未被反向打破」的口径）
            broken = False
            for i in win:
                a, b, c2 = ma5[i], ma10[i], ma20[i]
                if a is None or b is None or c2 is None:
                    continue
                if (kind == 'up' and a < b < c2) or (kind == 'dn' and a > b > c2):
                    broken = True
                    break
            shapes.append(dict(
                type='tuo' if kind == 'up' else 'ya',
                label=label,
                s=pts[0]['i'], e=fin,
                pts=[[p['i'], round(p['price'], 2), p['pair']] for p in pts],
                box=box_for(kind, pts, fin),
                stats=dict(up=round((hi / base - 1) * 100, 1), dn=round((lo / base - 1) * 100, 1),
                           c20=round((endc / base - 1) * 100, 1), broken=broken),
            ))
    return shapes


# ================================================================ 4. 缠论
def _fwd_perf(bars, ei, p):
    """信号后表现（从第 ei 根含当天起）：后 10 / 20 根收盘涨跌，期间最大有利 / 不利波动（相对信号价 p）"""
    n = len(bars)
    ah = max(b['h'] for b in bars[ei:])
    al = min(b['l'] for b in bars[ei:])
    return dict(f10=round((bars[min(n - 1, ei + 10)]['c'] / p - 1) * 100, 1),
                f20=round((bars[min(n - 1, ei + 20)]['c'] / p - 1) * 100, 1),
                mfe=round((ah / p - 1) * 100, 1),
                mae=round((al / p - 1) * 100, 1))


def _fwd_stats(bars, ei, p, is_buy):
    """一 / 二类买卖点的「仍成立」统计（收盘口径，与价托价压一致）：
    买点 → 之后任意一根收盘价跌破 p 才失效；卖点 → 之后任意一根收盘价涨破 p 才失效。
    盘中刺破不算（避免一两个点的插针就判死）。"""
    n = len(bars)
    if is_buy:
        broke = next((t for t in range(ei + 1, n) if bars[t]['c'] < p), None)
    else:
        broke = next((t for t in range(ei + 1, n) if bars[t]['c'] > p), None)
    out = dict(held=broke is None, broke_d=bars[broke]['d'] if broke is not None else None)
    out.update(_fwd_perf(bars, ei, p))
    return out


def _merge_inclusion(bars):
    """K线包含关系处理：相邻两根一根包住另一根 → 按当前方向合并成一根
    向上时取「高高」（高点取高、低点取高），向下时取「低低」"""
    merged = []
    trend = 1
    for i, b in enumerate(bars):
        h, l = b['h'], b['l']
        if not merged:
            merged.append(dict(h=h, l=l, ih=i, il=i, ib=i, ie=i))
            continue
        p = merged[-1]
        inside = (h <= p['h'] and l >= p['l'])
        cover = (h >= p['h'] and l <= p['l'])
        if inside or cover:
            p['ie'] = i                      # 这根合并K覆盖到的最右下原始K
            if trend >= 0:
                if h >= p['h']:
                    p['h'], p['ih'] = h, i
                if l >= p['l']:
                    p['l'], p['il'] = l, i
            else:
                if h <= p['h']:
                    p['h'], p['ih'] = h, i
                if l <= p['l']:
                    p['l'], p['il'] = l, i
        else:
            trend = 1 if h > p['h'] else -1
            merged.append(dict(h=h, l=l, ih=i, il=i, ib=i, ie=i))
    return merged


def _fractals(merged):
    """顶 / 底分型：中间那根合并K的高点、低点都高于(顶)或低于(底)左右两根
    ck = 这个分型被人看见的那根原始K（右侧合并K的最后一天，取 merged[k+1]['ie']）"""
    out = []
    for k in range(1, len(merged) - 1):
        a, b, c = merged[k - 1], merged[k], merged[k + 1]
        if b['h'] > a['h'] and b['h'] > c['h'] and b['l'] > a['l'] and b['l'] > c['l']:
            out.append(dict(k=k, type='top', i=b['ih'], price=b['h'], ck=c['ie']))
        elif b['l'] < a['l'] and b['l'] < c['l'] and b['h'] < a['h'] and b['h'] < c['h']:
            out.append(dict(k=k, type='bot', i=b['il'], price=b['l'], ck=c['ie']))
    return out


def _stroke_points(fractals):
    """分型 → 笔端点：同类型只保留更极端的一个；顶底交替且合并K间隔 >= 4 才成笔"""
    points = []
    for f in fractals:
        if not points:
            points.append(f)
            continue
        last = points[-1]
        if f['type'] == last['type']:
            more_extreme = ((f['type'] == 'top' and f['price'] > last['price']) or
                            (f['type'] == 'bot' and f['price'] < last['price']))
            if more_extreme:
                points[-1] = f
        elif f['k'] - last['k'] >= 4:
            points.append(f)
    return points


def _build_centers(bars, strokes):
    """连续三笔重叠 [ZD, ZG] 成中枢，之后与区间有重叠的笔算延伸。
    离开：紧跟的一笔完全在 ZG 上方(向上离开) / 完全在 ZD 下方(向下离开)。
    三买 / 三卖：离开后的第一笔反向回抽不再回到中枢里
      - 三买：离开后的下笔低点 > ZG（回踩不进中枢）→ 原压力变支撑
      - 三卖：离开后的上笔高点 < ZD（反抽不进中枢）→ 原支撑变压力
    之后任意一根最低 <= ZG（买）/ 最高 >= ZD（卖）→ 标「已回中枢（失效）」。"""
    n = len(bars)
    zs = []
    j = 0
    while j + 2 < len(strokes):
        s1, s2, s3 = strokes[j], strokes[j + 1], strokes[j + 2]
        zg = min(s1['hi'], s2['hi'], s3['hi'])
        zd = max(s1['lo'], s2['lo'], s3['lo'])
        if zg <= zd:
            j += 1
            continue
        k = j + 3
        while k < len(strokes):
            sk = strokes[k]
            if sk['lo'] <= zg and sk['hi'] >= zd:
                k += 1
            elif k + 1 < len(strokes) and strokes[k + 1]['lo'] <= zg and strokes[k + 1]['hi'] >= zd:
                # 这一笔出去了、下一笔又回到中枢里 → 仍算延伸（出去没站稳）
                k += 2
            else:
                break
        last_stroke = k - 1
        if k >= len(strokes):
            leave = 'none'
        elif strokes[k]['lo'] > zg:
            leave = 'up'
        elif strokes[k]['hi'] < zd:
            leave = 'dn'
        else:
            leave = 'none'

        # 中枢内实际重叠的笔数（跳过去的「出去又回来」那一笔不算）
        n_in = sum(1 for s in strokes[j:k] if s['lo'] <= zg and s['hi'] >= zd)

        zg_r, zd_r = round(zg, 2), round(zd, 2)  # 展示精度，三买三卖判定与显示保持一致
        x3 = None
        if leave in ('up', 'dn'):
            sk = strokes[k]          # 笔交替：向上离开后这一笔必是下笔（回抽），向下离开后必是上笔（反抽）
            ei = sk['i2']
            p3 = round(sk['p2'], 2)
            ck = sk.get('c2')            # 回抽笔端点被分型确认的那根 K（实盘确认日）
            lag = (ck - ei) if (ck is not None and ck > ei) else None
            if leave == 'up' and sk['p2'] < sk['p1'] and p3 > zg_r:
                # 失效：之后任一根「收盘」跌回中枢上沿以内（盘中刺破不算）
                broke = next((t for t in range(ei + 1, n) if bars[t]['c'] <= zg_r), None)
                x3 = dict(type='buy', i=ei, p=p3, d=bars[ei]['d'], ci=ck, lag=lag,
                          held=broke is None,
                          broke_d=bars[broke]['d'] if broke is not None else None,
                          **_fwd_perf(bars, ei, p3))
            elif leave == 'dn' and sk['p2'] > sk['p1'] and p3 < zd_r:
                broke = next((t for t in range(ei + 1, n) if bars[t]['c'] >= zd_r), None)
                x3 = dict(type='sell', i=ei, p=p3, d=bars[ei]['d'], ci=ck, lag=lag,
                          held=broke is None,
                          broke_d=bars[broke]['d'] if broke is not None else None,
                          **_fwd_perf(bars, ei, p3))

        zs.append(dict(s=min(s1['i1'], s1['i2']),
                       e=max(strokes[last_stroke]['i1'], strokes[last_stroke]['i2']),
                       zd=zd_r, zg=zg_r, n=n_in, leave=leave, x3=x3))
        j = k
    return zs


def _divergences(bars, strokes, dif, hist):
    """笔端点背驰：同方向相邻两笔（t 与 t-2）比较
    上涨笔价格新高但端点 DIF 没创新高 → 顶背驰；下跌笔价格新低但 DIF 没创新低 → 底背驰
    （只认 DIF；柱面积仅记录作参考，不单独触发）"""
    out = []
    for t in range(2, len(strokes)):
        a, b = strokes[t], strokes[t - 2]
        up = a['p2'] > a['p1']
        if up != (b['p2'] > b['p1']):
            continue
        area = sum(hist[a['i1']:a['i2'] + 1])
        area0 = sum(hist[b['i1']:b['i2'] + 1])
        top = up and a['p2'] > b['p2'] and dif[a['i2']] < dif[b['i2']]
        bot = (not up) and a['p2'] < b['p2'] and dif[a['i2']] > dif[b['i2']]
        if not (top or bot):
            continue
        out.append(dict(t=t, i=a['i2'], d=bars[a['i2']]['d'], type='顶背驰' if top else '底背驰',
                        p=a['p2'], p0=b['p2'], dif=round(dif[a['i2']], 2), dif0=round(dif[b['i2']], 2),
                        area=round(area, 1), area0=round(area0, 1)))
    return out


def _buy_sell_points(bars, strokes, div):
    """一 / 二类买卖点（简化日线笔）：
    一买 = 底背驰的笔端点；一卖 = 顶背驰的笔端点
    二买 = 一买后第一次回调笔的低点不破一买低点（中间收盘从未跌破过一买低点）
    二卖 = 一卖后第一次反弹笔的高点不破一卖高点（中间收盘从未涨破过一卖高点）
    ci  = 该笔端点被「分型右侧」确认的那根 K（节拍比端点晚 lag 根，实盘只能在这天之后才认得出来）"""
    n = len(bars)
    bp = []

    def _conf(stroke, e):
        """该笔端点的分型确认K：滞后根数 + 确认日文字"""
        ck = stroke.get('c2')
        if ck is None or ck <= e:
            return None, ''
        return ck, '｜分型确认 %s（滞后 %d 根）' % (bars[ck]['d'], ck - e)

    for d0 in div:
        t = d0['t']
        is_buy = d0['type'] == '底背驰'
        e1, p1 = strokes[t]['i2'], round(strokes[t]['p2'], 2)
        ck1, ck1_txt = _conf(strokes[t], e1)
        bp.append(dict(t='1b' if is_buy else '1s', i=e1, p=p1, d=bars[e1]['d'], ci=ck1,
                       note='%s：价 %.2f 创新%s vs 前 %.2f，DIF %.2f vs %.2f%s' % (
                           '底背驰' if is_buy else '顶背驰', strokes[t]['p2'],
                           '低' if is_buy else '高', d0['p0'], d0['dif'], d0['dif0'], ck1_txt),
                       ref=round(d0['p0'], 2), **_fwd_stats(bars, e1, p1, is_buy)))
        if t + 2 >= len(strokes):
            continue
        e2, p2 = strokes[t + 2]['i2'], round(strokes[t + 2]['p2'], 2)
        if is_buy:
            if p2 <= p1:
                continue
            # 一买 → 二买之间，一买低点不能被收盘跌破，否则这个二买不成立
            if min(bars[x]['c'] for x in range(e1 + 1, e2 + 1)) <= p1:
                continue
        else:
            if p2 >= p1:
                continue
            if max(bars[x]['c'] for x in range(e1 + 1, e2 + 1)) >= p1:
                continue
        ck2, ck2_txt = _conf(strokes[t + 2], e2)
        bp.append(dict(t='2b' if is_buy else '2s', i=e2, p=p2, d=bars[e2]['d'], ci=ck2,
                       note='%s %.2f 后第一次%s不破%s：%s %.2f（%s %.2f）%s' % (
                           '一买' if is_buy else '一卖', p1, '回调' if is_buy else '反弹',
                           '新低' if is_buy else '新高', '低点' if is_buy else '高点', p2,
                           '高于一买' if is_buy else '低于一卖', p1, ck2_txt),
                       ref=p1, **_fwd_stats(bars, e2, p2, is_buy)))
    bp.sort(key=lambda x: x['i'])
    return bp


def _strokes(points):
    return [dict(i1=a['i'], i2=b['i'], p1=a['price'], p2=b['price'],
                 c1=a.get('ck'), c2=b.get('ck'),
                 hi=max(a['price'], b['price']), lo=min(a['price'], b['price']))
            for a, b in zip(points, points[1:])]


def chan_build(bars, dif=None, hist=None):
    """缠论中枢（简化日线笔级别）：包含合并 → 分型 → 笔 → 三笔重叠成中枢 → 延伸 / 离开 / 三买三卖
    传入 dif/hist 时顺带算背驰与一 / 二类买卖点。"""
    merged = _merge_inclusion(bars)
    fractals = _fractals(merged)
    points = _stroke_points(fractals)
    strokes = _strokes(points)
    zs = _build_centers(bars, strokes)
    div = _divergences(bars, strokes, dif, hist) if (dif is not None and hist is not None) else []
    bp = _buy_sell_points(bars, strokes, div) if div else []
    return dict(bi=[[p['i'], round(p['price'], 2), p['type']] for p in points],
                zs=zs, div=div, bp=bp, merged_n=len(merged), fractal_n=len(fractals))


# ================================================================ 5. 共振区
def combo_build(chan, shapes):
    """缠论中枢 × 价托/价压箱体：价格区间有重叠 → 共振区（托=共振支撑，压=共振压力）
    ratio = 重叠高度 / 两者里较窄的那个区间高度（100% = 窄的完全落在宽的里面）
    alive = 托/压带还在延续 且 中枢还没被有效离开（或它就是最新一个中枢）"""
    zs = chan['zs']
    last_zi = len(zs) - 1
    out = []
    for zi, z in enumerate(zs):
        z_alive = (z['leave'] == 'none') or (zi == last_zi)
        for si, sh in enumerate(shapes):
            b = sh['box']
            lo, hi = max(z['zd'], b['bot']), min(z['zg'], b['top'])
            if hi - lo <= 0.005:
                continue
            w = min(z['zg'] - z['zd'], b['top'] - b['bot'])
            s, e = max(z['s'], sh['s']), min(z['e'], b['e'])
            out.append(dict(kind='sup' if sh['type'] == 'tuo' else 'res',
                            bot=round(lo, 2), top=round(hi, 2),
                            ratio=int(round((hi - lo) / w * 100)) if w > 0 else 0,
                            zi=zi, si=si, zs=[z['zd'], z['zg']], sh=[b['bot'], b['top']],
                            sh_type=sh['type'], sh_end=sh['e'], s=s, e=e, t_overlap=e >= s,
                            alive=(b['reason'] == 'alive' and z_alive)))
    out.sort(key=lambda x: (-int(x['alive']), -x['e']))
    return out


# ================================================================ 6. 渲染输出
def build_payload(code_disp, name, bars, ma5, ma10, ma20, shapes, macd, view=250):
    dif, dea, hist, mcross = macd if macd else (None, None, None, [])
    chan = chan_build(bars, dif, hist)
    return dict(
        code=code_disp, name=name, asof=bars[-1]['d'], view=view,
        last=dict(o=bars[-1]['o'], h=bars[-1]['h'], l=bars[-1]['l'], c=bars[-1]['c'],
                  v=bars[-1]['v'], chg=round((bars[-1]['c'] / bars[-2]['c'] - 1) * 100, 2)),
        bars=[[x['d'], x['o'], x['h'], x['l'], x['c'], x['v']] for x in bars],
        ma5=[None if v is None else round(v, 2) for v in ma5],
        ma10=[None if v is None else round(v, 2) for v in ma10],
        ma20=[None if v is None else round(v, 2) for v in ma20],
        shapes=shapes, chan=chan,
        macd=dict(dif=[round(v, 3) for v in dif], dea=[round(v, 3) for v in dea],
                  hist=[round(v, 3) for v in hist], cross=mcross) if dif else None,
        combo=combo_build(chan, shapes),
    )


def load_levels(path):
    """读观察价位 JSON 并校验结构（k=res/sup/stop/zone；zone 用 bot/top，其余用 p）"""
    lv = json.load(open(path, encoding='utf-8'))
    if isinstance(lv, list):
        lv = {'items': lv}
    for i, it in enumerate(lv.get('items') or []):
        k = it.get('k')
        if k not in ('res', 'sup', 'stop', 'zone'):
            raise SystemExit('观察价位第 %d 条 k=%r 不合法（只能是 res/sup/stop/zone）' % (i + 1, k))
        try:
            if k == 'zone':
                it['bot'], it['top'] = float(it['bot']), float(it['top'])
            else:
                it['p'] = float(it['p'])
        except (KeyError, TypeError, ValueError):
            raise SystemExit('观察价位第 %d 条缺少数值字段（zone 要 bot/top，其余要 p）' % (i + 1))
    return lv


def render_main(tpl, data, levels):
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    lvjs = ''
    if levels is not None:
        lvjs = 'const LVP = ' + json.dumps(levels, ensure_ascii=False, separators=(',', ':')) + ';'
    return (tpl.replace('/*__DATA__*/', payload)
               .replace('/*__LEVELS__*/', lvjs)
               .replace('__NAME__', data['name'])
               .replace('__CODE__', data['code']))


def render_zs(ztpl, data):
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    return (ztpl.replace('/*__DATA__*/', payload)
                .replace('__NAME__', data['name'])
                .replace('__CODE__', data['code'])
                .replace('__ASOF__', data['asof'])
                .replace('__NZ__', str(len(data['chan']['zs']))))


def remove_stale_zs(out_dir, name, keep_path):
    """中枢个数变化后，删掉同一目录下旧的中枢页（如 思看科技_缠论5中枢.html），避免留旧文件"""
    keep = os.path.abspath(keep_path)
    for fn in os.listdir(out_dir):
        if fn.startswith(name + '_缠论') and fn.endswith('中枢.html'):
            p = os.path.abspath(os.path.join(out_dir, fn))
            if p != keep:
                try:
                    os.remove(p)
                    print('清理旧中枢页 -> ' + fn)
                except OSError:
                    pass


# ================================================================ 7. CLI
def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

    ap = argparse.ArgumentParser(description='K线 价托/价压 + 缠论中枢 + MACD 标注图')
    ap.add_argument('--code', required=True, help='股票代码：300829 / 300829.SZ / sz300829')
    ap.add_argument('--name', default='', help='股票名称（不填则用行情接口返回的名称）')
    ap.add_argument('--out', default='', help='输出 HTML 路径（默认 ./<名称>_价托价压K线图.html）')
    ap.add_argument('--start', default='', help='起始日 YYYYMMDD（默认今天往前 620 天）')
    ap.add_argument('--end', default='', help='结束日 YYYYMMDD（默认今天）')
    ap.add_argument('--count', type=int, default=640, help='最多取多少根日K（默认 640）')
    ap.add_argument('--warmup', type=int, default=60, help='前 N 根不识别交叉（避开均线起步噪音，默认 60）')
    ap.add_argument('--from-json', default='', help='不用行情接口，读本地 JSON：[[date,o,h,l,c,v],...] 或 {"bars":[...]}')
    ap.add_argument('--no-snapshot', action='store_true', help='不合并当日快照')
    ap.add_argument('--no-zs-page', action='store_true', help='不生成「缠论中枢逐个放大」附加页')
    ap.add_argument('--levels', default='', help='观察价位 JSON：{"items":[{"k":"res|sup|stop|zone","p":价,"label":"图上标签","act":"做什么","why":"依据"}]}（zone 用 top/bot）')
    ap.add_argument('--view', type=int, default=250, help='默认显示最近 N 根（默认 250；60=近三月 120=近半年 0=全部）')
    a = ap.parse_args()

    sym, disp = norm_code(a.code)
    snap_state = 'none'
    if a.from_json:
        bars = load_json_bars(a.from_json)
        name = a.name or os.path.splitext(os.path.basename(a.from_json))[0]
    else:
        today = date.today()

        def fmt8(dt):
            return '%04d%02d%02d' % (dt.year, dt.month, dt.day)

        def dash(x):
            return '%s-%s-%s' % (x[:4], x[4:6], x[6:8]) if len(x) == 8 and x.isdigit() else x

        start = a.start or fmt8(today - timedelta(days=620))
        end = a.end or fmt8(today)
        name, bars, snap = fetch_tencent(sym, dash(start), dash(end), a.count)
        if a.name:
            name = a.name
        if not name:
            name = disp
        if not a.no_snapshot:
            bars, snap_state = merge_snapshot(bars, snap)

    bars = validate_bars(bars)
    if len(bars) < 80:
        raise SystemExit('日K只有 %d 根，不够识别（至少 80 根）' % len(bars))

    closes = [b['c'] for b in bars]
    ma5, ma10, ma20 = sma(closes, 5), sma(closes, 10), sma(closes, 20)
    crosses = detect_crosses(bars, ma5, ma10, ma20, a.warmup)
    tuo_groups = group_crosses(crosses, 'up')
    ya_groups = group_crosses(crosses, 'dn')
    shapes = build_shapes(bars, ma5, ma10, ma20, tuo_groups, ya_groups)
    macd = macd_build(bars)
    data = build_payload(disp, name, bars, ma5, ma10, ma20, shapes, macd, view=a.view)

    levels = load_levels(a.levels) if a.levels else None
    html = render_main(open(TPL, encoding='utf-8').read(), data, levels)

    out = os.path.abspath(a.out or ('%s_价托价压K线图.html' % name))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)

    zs_out = ''
    zs_list = data['chan']['zs']
    if not a.no_zs_page and zs_list:
        zs_out = os.path.join(os.path.dirname(out), '%s_缠论%d中枢.html' % (name, len(zs_list)))
        zhtml = render_zs(open(ZS_TPL, encoding='utf-8').read(), data)
        with open(zs_out, 'w', encoding='utf-8') as f:
            f.write(zhtml)
        remove_stale_zs(os.path.dirname(out), name, zs_out)

    # ---------------- 终端摘要（给汇报用） ----------------
    n = len(bars)
    print('OK %s %s  bars=%d  %s -> %s  last=%.2f (%+.2f%%)  snapshot=%s' % (
        name, disp, n, bars[0]['d'], bars[-1]['d'], bars[-1]['c'],
        (bars[-1]['c'] / bars[-2]['c'] - 1) * 100, snap_state))
    print('MA5 %.2f  MA10 %.2f  MA20 %.2f' % (ma5[-1], ma10[-1], ma20[-1]))
    print('shapes=%d (价托 %d / 价压 %d)' % (len(shapes), len(tuo_groups), len(ya_groups)))
    ch = data['chan']
    LV = {'none': '延伸中', 'up': '向上离开', 'dn': '向下离开'}
    print('chan: 合并K %d · 分型 %d · 笔端点 %d · 中枢 %d' % (ch['merged_n'], ch['fractal_n'], len(ch['bi']), len(ch['zs'])))
    for k, z in enumerate(ch['zs']):
        print('  中枢%d %s -> %s | %.2f-%.2f (%+.1f%%) | %d笔 | %s' % (
            k + 1, bars[z['s']]['d'], bars[z['e']]['d'], z['zd'], z['zg'],
            (z['zg'] / z['zd'] - 1) * 100, z['n'], LV[z['leave']]))
        if z.get('x3'):
            x = z['x3']
            print('     %s %s @%.2f | f10 %+.1f%% f20 %+.1f%% | %s' % (
                '三买' if x['type'] == 'buy' else '三卖', x['d'], x['p'], x['f10'], x['f20'],
                '未回中枢' if x['held'] else '已回中枢 ' + (x['broke_d'] or '')))
    REASON = {'alive': '延续', 'break': '已破', 'reverse': '三线反转'}
    for s in shapes:
        b = s['box']
        st = s['stats']
        pts = ' / '.join('%s %s' % (bars[p[0]]['d'][5:], p[2]) for p in s['pts'])
        print('- %s 完成 %s | %s | 箱体 %.2f-%.2f 延伸至 %s (%s) | 后20日 涨%.1f%% 跌%.1f%% 收%.1f%% %s' % (
            s['label'], bars[s['e']]['d'], pts, b['bot'], b['top'], b['end_d'], REASON[b['reason']],
            st['up'], st['dn'], st['c20'], '已失效' if st['broken'] else '未破'))
    dif, dea, hist, mc = macd
    print('MACD(12,26,9): DIF %.3f  DEA %.3f  柱 %.3f (%s) | 零轴%s | 最近交叉: %s' % (
        dif[-1], dea[-1], hist[-1], '红柱' if hist[-1] >= 0 else '绿柱',
        '上方' if dif[-1] >= 0 else '下方',
        ('%s %s' % (bars[mc[-1]['i']]['d'], '金叉' if mc[-1]['kind'] == 'g' else '死叉')) if mc else '无'))
    for x in ch.get('div', [])[-4:]:
        print('  %s %s | 价 %.2f vs 前 %.2f | DIF %.2f vs %.2f | 柱面积 %.1f vs %.1f' % (
            x['type'], x['d'], x['p'], x['p0'], x['dif'], x['dif0'], x['area'], x['area0']))
    BPN = {'1b': '一买', '2b': '二买', '1s': '一卖', '2s': '二卖'}
    bpl = ch.get('bp', [])
    cnt = {k: sum(1 for x in bpl if x['t'] == k) for k in ('1b', '2b', '1s', '2s')}
    print('买卖点(1/2类): 一买 %d / 二买 %d / 一卖 %d / 二卖 %d' % (cnt['1b'], cnt['2b'], cnt['1s'], cnt['2s']))
    for x in bpl[-8:]:
        print('  %s %s @%.2f | 后10 %+.1f%% 后20 %+.1f%% 最高 %+.1f%% 最低 %+.1f%% | %s' % (
            BPN[x['t']], x['d'], x['p'], x['f10'], x['f20'], x['mfe'], x['mae'],
            '仍成立' if x['held'] else '已失效 ' + (x['broke_d'] or '')))
    cb = data['combo']
    alive_cb = [x for x in cb if x['alive']]
    print('combo: 共振区 %d 个（当前有效 %d 个）' % (len(cb), len(alive_cb)))
    for x in alive_cb[:8]:
        print('  %s %.2f-%.2f | 中枢%d %.2f-%.2f × %s#%d %.2f-%.2f | 重叠 %d%%' % (
            '共振支撑' if x['kind'] == 'sup' else '共振压力', x['bot'], x['top'], x['zi'] + 1,
            x['zs'][0], x['zs'][1], '价托' if x['sh_type'] == 'tuo' else '价压', x['si'] + 1,
            x['sh'][0], x['sh'][1], x['ratio']))
    print('HTML -> ' + out)
    if zs_out:
        print('ZS   -> ' + zs_out)


if __name__ == '__main__':
    main()
