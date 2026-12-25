# -*- coding: utf-8 -*-
"""K线「价托 / 价压 + 水平箱体」标注图生成器（零依赖，Python 3 标准库）

用法：
  python make_chart.py --code 300829 --name 金丹科技
  python make_chart.py --code 600519 --out D:/report/茅台.html
  python make_chart.py --code 300829 --from-json bars.json   # 用自有数据（行情接口不可用时）

产出：单个 HTML 文件（数据内嵌，双击即开，可缩放/拖动/悬停）。
"""
import argparse, json, os, sys, time, urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(HERE, '..', 'assets', 'template.html')
ZS_TPL = os.path.join(HERE, '..', 'assets', 'zs_template.html')

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'


# ---------------------------------------------------------------- 行情获取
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
    from datetime import datetime as _dt
    try:
        _dt.strptime(str(s), '%Y-%m-%d')
        return len(str(s)) == 10
    except Exception:
        return False


def _fix_dates(bars):
    """腾讯接口偶尔返回坏日期（如 2026-12-04）：用前一根有效日期往后补工作日（优先对齐后一根有效日期）"""
    from datetime import date as _date, timedelta as _td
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
        prev = _date.fromisoformat(bars[i - 1]['d']) if i > 0 else _date.fromisoformat(bars[j]['d']) - _td(days=need * 2)
        nxt = _date.fromisoformat(bars[j]['d']) if j < n else None
        cand = []
        if nxt is not None:
            cur, back = nxt, []
            while len(back) < need:
                cur -= _td(days=1)
                if cur.weekday() >= 5:
                    continue
                if cur <= prev:
                    break
                back.append(cur.isoformat())
            if len(back) == need:
                cand = list(reversed(back))
        if len(cand) < need:
            cand, cur = [], prev
            while len(cand) < need:
                cur += _td(days=1)
                if cur.weekday() >= 5:
                    continue
                cand.append(cur.isoformat())
        for k in range(need):
            bars[i + k]['d'] = cand[k]
            print('WARN 修正坏日期 #%d -> %s' % (i + k, cand[k]))
        i = j
    return bars


def fetch_tencent(sym, start, end, count=640):
    """腾讯行情前复权日K + 当日快照。返回 (name, bars, snapshot_or_None)"""
    url = ('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,%s,%s,%d,qfq'
           % (sym, start, end, count))
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Referer': 'https://gu.qq.com/'})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.loads(r.read().decode('utf-8', 'ignore'))
    node = (raw.get('data') or {}).get(sym)
    if not node:
        raise RuntimeError('腾讯接口没返回 %s 的数据：%s' % (sym, str(raw)[:200]))
    rows = node.get('qfqday') or node.get('day') or []
    if not rows:
        raise RuntimeError('%s 日K为空（停牌 / 代码不存在 / 区间不对）' % sym)
    bars = [dict(d=str(r[0]), o=float(r[1]), c=float(r[2]), h=float(r[3]), l=float(r[4]), v=float(r[5]))
            for r in rows]
    _fix_dates(bars)
    for _i in range(1, len(bars)):
        if bars[_i]['d'] <= bars[_i - 1]['d']:
            raise RuntimeError('日K日期乱序：%s -> %s（第 %d 根）' % (bars[_i - 1]['d'], bars[_i]['d'], _i))
    # 腾讯接口对科创板（688/689）返回的成交量单位是「股」，其余板块是「手」；统一换算成「手」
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


# ---------------------------------------------------------------- 形态识别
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


def detect(bars, warmup=60):
    """返回 (ma5, ma10, ma20, tuo_groups, ya_groups, crosses)"""
    n = len(bars)
    closes = [b['c'] for b in bars]
    ma5, ma10, ma20 = sma(closes, 5), sma(closes, 10), sma(closes, 20)

    crosses = []
    for i in range(max(warmup, 20), n):
        for (a, b, an, bn) in ((ma5, ma10, 'MA5', 'MA10'), (ma5, ma20, 'MA5', 'MA20'), (ma10, ma20, 'MA10', 'MA20')):
            if a[i - 1] is None or b[i - 1] is None:
                continue
            if a[i - 1] <= b[i - 1] and a[i] > b[i]:
                crosses.append(dict(i=i, d=bars[i]['d'], kind='up', pair=an + '/' + bn,
                                    price=round((a[i] + b[i]) / 2, 3)))
            elif a[i - 1] >= b[i - 1] and a[i] < b[i]:
                crosses.append(dict(i=i, d=bars[i]['d'], kind='dn', pair=an + '/' + bn,
                                    price=round((a[i] + b[i]) / 2, 3)))
    crosses.sort(key=lambda x: (x['i'], x['pair']))

    def cluster(sign_kind):
        ev = [c for c in crosses if c['kind'] == sign_kind]
        used = [False] * len(ev)
        groups = []
        for i in range(len(ev)):
            if used[i]:
                continue
            grp = [ev[i]]
            used[i] = True
            for j in range(i + 1, len(ev)):
                if used[j]:
                    continue
                if ev[j]['i'] - grp[-1]['i'] <= 20 and len(set([g['pair'] for g in grp] + [ev[j]['pair']])) <= 3:
                    grp.append(ev[j])
                    used[j] = True
                    if len(set(g['pair'] for g in grp)) == 3:
                        break
            groups.append(grp)
        return groups

    def bucket(sign_kind):
        out = []
        for grp in cluster(sign_kind):
            if len(set(g['pair'] for g in grp)) == 3:
                out.append(dict(pts=sorted(grp, key=lambda x: x['i'])))
        return out

    return ma5, ma10, ma20, bucket('up'), bucket('dn'), crosses


def build(bars, ma5, ma10, ma20, tuo, ya, warmup=60):
    """清洗形态（同一段只留最后三个不同 pair 的交叉）→ 计算箱体 + 20 日统计"""
    n = len(bars)

    def clean(group):
        chosen, pairs = [], set()
        for c in reversed(group):
            if c['pair'] in pairs:
                continue
            chosen.append(c)
            pairs.add(c['pair'])
            if len(chosen) == 3:
                break
        return sorted(chosen, key=lambda x: x['i'])

    def box_for(kind, pts, fin):
        """水平箱体：上沿/下沿 = 三角三个交叉价的最高/最低；
        从第一个交叉点向右延伸，直到收盘跌破下沿(价托)/涨破上沿(价压) 或 三线反向排列"""
        prices = [p['price'] for p in pts]
        top, bot = max(prices), min(prices)
        end, reason = fin, 'alive'
        for i in range(fin + 1, n):
            a, b, c2 = ma5[i], ma10[i], ma20[i]
            if None in (a, b, c2):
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
    for kind, label, bucket in (('up', '价托', tuo), ('dn', '价压', ya)):
        for g in bucket:
            pts = clean(g['pts'])
            if len(pts) < 3:
                continue
            fin = pts[-1]['i']
            base = bars[fin]['c']
            w = range(fin + 1, min(fin + 21, n))
            hi = max(bars[i]['h'] for i in w) if len(w) else base
            lo = min(bars[i]['l'] for i in w) if len(w) else base
            endc = bars[min(fin + 20, n - 1)]['c'] if fin < n - 1 else base
            broken = False
            for i in range(fin + 1, min(fin + 21, n)):
                a, b, c2 = ma5[i], ma10[i], ma20[i]
                if None in (a, b, c2):
                    continue
                if kind == 'up' and a < b < c2:
                    broken = True
                    break
                if kind == 'dn' and a > b > c2:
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


def ema(vals, k):
    out = []
    a = vals[0]
    for i, v in enumerate(vals):
        a = v if i == 0 else a + (v - a) * (2.0 / (k + 1))
        out.append(a)
    return out


def macd_build(bars):
    """MACD(12,26,9)，A股口径：DIF=EMA12-EMA26，DEA=EMA9(DIF)，柱=(DIF-DEA)*2。
    返回 (dif, dea, hist, crosses)；crosses=[{i,d,kind:'g'金叉|'d'死叉',dif,dea}]"""
    closes = [b['c'] for b in bars]
    e12, e26 = ema(closes, 12), ema(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, 9)
    hist = [(a - b) * 2 for a, b in zip(dif, dea)]
    crosses = []
    for i in range(1, len(bars)):
        if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:
            crosses.append(dict(i=i, d=bars[i]['d'], kind='g', dif=round(dif[i], 3), dea=round(dea[i], 3)))
        elif dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]:
            crosses.append(dict(i=i, d=bars[i]['d'], kind='d', dif=round(dif[i], 3), dea=round(dea[i], 3)))
    return dif, dea, hist, crosses


def chan_build(bars, dif=None, hist=None):
    """缠论中枢（简化日线笔级别）：
    包含关系处理 → 分型 → 笔（顶底交替，合并K线间隔>=4）→ 连续三笔重叠成中枢 + 延伸
    传入 dif/hist 时顺带识别笔端点上的 MACD 背驰（价格新高/新低，但 DIF 或柱面积没跟上）"""
    n = len(bars)
    merged = []
    trend = 1
    for i, b in enumerate(bars):
        h, l = b['h'], b['l']
        if not merged:
            merged.append(dict(h=h, l=l, ih=i, il=i))
            continue
        p = merged[-1]
        if (h <= p['h'] and l >= p['l']) or (h >= p['h'] and l <= p['l']):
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
            merged.append(dict(h=h, l=l, ih=i, il=i))
    m = len(merged)

    fractals = []
    for k in range(1, m - 1):
        a, b, c = merged[k - 1], merged[k], merged[k + 1]
        if b['h'] > a['h'] and b['h'] > c['h'] and b['l'] > a['l'] and b['l'] > c['l']:
            fractals.append(dict(k=k, type='top', i=b['ih'], price=b['h']))
        elif b['l'] < a['l'] and b['l'] < c['l'] and b['h'] < a['h'] and b['h'] < c['h']:
            fractals.append(dict(k=k, type='bot', i=b['il'], price=b['l']))

    points = []
    for f in fractals:
        if not points:
            points.append(f)
            continue
        last = points[-1]
        if f['type'] == last['type']:
            if (f['type'] == 'top' and f['price'] > last['price']) or (f['type'] == 'bot' and f['price'] < last['price']):
                points[-1] = f
        elif f['k'] - last['k'] >= 4:
            points.append(f)

    strokes = [dict(i1=a['i'], i2=b['i'], p1=a['price'], p2=b['price'],
                    hi=max(a['price'], b['price']), lo=min(a['price'], b['price']))
               for a, b in zip(points, points[1:])]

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
                k += 2
            else:
                break
        end_stroke = k - 1
        if k >= len(strokes):
            leave = 'none'
        elif strokes[k]['lo'] > zg:
            leave = 'up'
        elif strokes[k]['hi'] < zd:
            leave = 'dn'
        else:
            leave = 'none'
        x3 = None
        if leave in ('up', 'dn') and k < len(strokes):
            sk = strokes[k]
            ei = sk['i2']
            if leave == 'up' and sk['p2'] < sk['p1']:      # 向上离开后的向下回抽笔：低点仍在 ZG 上方 = 三买
                broke = next((t for t in range(ei + 1, n) if bars[t]['l'] <= zg), None)
                ah = max(bars[t]['h'] for t in range(ei, n))
                al = min(bars[t]['l'] for t in range(ei, n))
                x3 = dict(type='buy', i=ei, p=round(sk['p2'], 2), d=bars[ei]['d'], held=broke is None,
                          broke_d=bars[broke]['d'] if broke is not None else None,
                          f10=round((bars[min(n - 1, ei + 10)]['c'] / sk['p2'] - 1) * 100, 1),
                          f20=round((bars[min(n - 1, ei + 20)]['c'] / sk['p2'] - 1) * 100, 1),
                          mfe=round((ah / sk['p2'] - 1) * 100, 1), mae=round((al / sk['p2'] - 1) * 100, 1))
            elif leave == 'dn' and sk['p2'] > sk['p1']:    # 向下离开后的向上反抽笔：高点仍在 ZD 下方 = 三卖
                broke = next((t for t in range(ei + 1, n) if bars[t]['h'] >= zd), None)
                ah = max(bars[t]['h'] for t in range(ei, n))
                al = min(bars[t]['l'] for t in range(ei, n))
                x3 = dict(type='sell', i=ei, p=round(sk['p2'], 2), d=bars[ei]['d'], held=broke is None,
                          broke_d=bars[broke]['d'] if broke is not None else None,
                          f10=round((bars[min(n - 1, ei + 10)]['c'] / sk['p2'] - 1) * 100, 1),
                          f20=round((bars[min(n - 1, ei + 20)]['c'] / sk['p2'] - 1) * 100, 1),
                          mfe=round((ah / sk['p2'] - 1) * 100, 1), mae=round((al / sk['p2'] - 1) * 100, 1))
        zs.append(dict(s=min(s1['i1'], s1['i2']), e=max(strokes[end_stroke]['i1'], strokes[end_stroke]['i2']),
                       zd=round(zd, 2), zg=round(zg, 2), n=k - j, leave=leave, x3=x3))
        j = k

    div = []
    if dif is not None and hist is not None:
        for t in range(2, len(strokes)):
            a, b = strokes[t], strokes[t - 2]
            d_up = a['p2'] > a['p1']
            if d_up != (b['p2'] > b['p1']):
                continue
            area = sum(hist[a['i1']:a['i2'] + 1])
            area0 = sum(hist[b['i1']:b['i2'] + 1])
            # 背驰只看 DIF：价格新高/新低，DIF 没跟上（柱面积只作参考，不单独触发）
            if d_up and a['p2'] > b['p2'] and dif[a['i2']] < dif[b['i2']]:
                div.append(dict(t=t, i=a['i2'], d=bars[a['i2']]['d'], type='顶背驰', p=a['p2'], p0=b['p2'],
                                dif=round(dif[a['i2']], 2), dif0=round(dif[b['i2']], 2),
                                area=round(area, 1), area0=round(area0, 1)))
            elif (not d_up) and a['p2'] < b['p2'] and dif[a['i2']] > dif[b['i2']]:
                div.append(dict(t=t, i=a['i2'], d=bars[a['i2']]['d'], type='底背驰', p=a['p2'], p0=b['p2'],
                                dif=round(dif[a['i2']], 2), dif0=round(dif[b['i2']], 2),
                                area=round(area, 1), area0=round(area0, 1)))

    return dict(bi=[[p['i'], round(p['price'], 2), p['type']] for p in points],
                zs=zs, div=div, merged_n=m, fractal_n=len(fractals))


def combo_build(chan, shapes):
    """缠论中枢 × 价托/价压箱体：价格区间重叠 → 共振区（托=共振支撑，压=共振压力）。
    同时重叠的时段 s..e = 两者时间区间的交集；alive=两边都还没失效"""
    out = []
    for zi, z in enumerate(chan['zs']):
        for si, sh in enumerate(shapes):
            b = sh['box']
            lo, hi = max(z['zd'], b['bot']), min(z['zg'], b['top'])
            if hi - lo <= 0.005:
                continue
            w = min(z['zg'] - z['zd'], b['top'] - b['bot'])
            s, e = max(z['s'], sh['s']), min(z['e'], b['e'])
            out.append(dict(kind='sup' if sh['type'] == 'tuo' else 'res', bot=round(lo, 2), top=round(hi, 2),
                            ratio=int(round((hi - lo) / w * 100)), zi=zi, si=si,
                            zs=[z['zd'], z['zg']], sh=[b['bot'], b['top']], sh_type=sh['type'], sh_end=sh['e'],
                            s=s, e=e, t_overlap=e >= s,
                            alive=(b['reason'] == 'alive' and (z['leave'] == 'none' or zi == len(chan['zs']) - 1))))
    out.sort(key=lambda x: (-int(x['alive']), -x['e']))
    return out


def final_payload(code_disp, name, bars, ma5, ma10, ma20, shapes, macd=None):
    dif, dea, hist, mcross = macd if macd else (None, None, None, [])
    chan = chan_build(bars, dif, hist)
    return dict(
        code=code_disp, name=name, asof=bars[-1]['d'],
        last=dict(o=bars[-1]['o'], h=bars[-1]['h'], l=bars[-1]['l'], c=bars[-1]['c'],
                  v=bars[-1]['v'], chg=round((bars[-1]['c'] / bars[-2]['c'] - 1) * 100, 2)),
        bars=[[x['d'], x['o'], x['h'], x['l'], x['c'], x['v']] for x in bars],
        ma5=[None if v is None else round(v, 2) for v in ma5],
        ma10=[None if v is None else round(v, 2) for v in ma10],
        ma20=[None if v is None else round(v, 2) for v in ma20],
        shapes=shapes,
        chan=chan,
        macd=dict(dif=[round(v, 3) for v in dif], dea=[round(v, 3) for v in dea],
                  hist=[round(v, 3) for v in hist], cross=mcross) if dif else None,
        combo=combo_build(chan, shapes),
    )


def load_json_bars(path):
    """读入自有数据：[[date,o,h,l,c,v], ...] 或 {"bars":[...]}（o,h,l,c 顺序，量单位=手）"""
    d = json.load(open(path, encoding='utf-8'))
    rows = d['bars'] if isinstance(d, dict) else d
    bars = []
    for r in rows:
        if isinstance(r, dict):
            bars.append(dict(d=r['d'] if 'd' in r else r['date'], o=float(r['o']), h=float(r['h']),
                             l=float(r['l']), c=float(r['c']), v=float(r.get('v', r.get('volume', 0)))))
        else:
            bars.append(dict(d=str(r[0]), o=float(r[1]), h=float(r[2]), l=float(r[3]),
                             c=float(r[4]), v=float(r[5])))
    bars.sort(key=lambda x: x['d'])
    return bars


def main():
    ap = argparse.ArgumentParser(description='K线 价托/价压 + 水平箱体 标注图')
    ap.add_argument('--code', required=True, help='股票代码：300829 / 300829.SZ / sz300829')
    ap.add_argument('--name', default='', help='股票名称（不填则用行情接口返回的名称）')
    ap.add_argument('--out', default='', help='输出 HTML 路径（默认 ./<名称>_价托价压K线图.html）')
    ap.add_argument('--start', default='', help='起始日 YYYYMMDD（默认今天往前 620 天）')
    ap.add_argument('--end', default='', help='结束日 YYYYMMDD（默认今天）')
    ap.add_argument('--count', type=int, default=640, help='最多取多少根日K（默认 640）')
    ap.add_argument('--warmup', type=int, default=60, help='前 N 根不识别交叉（避开均线起步噪音，默认 60）')
    ap.add_argument('--from-json', default='', help='不用行情接口，读本地 JSON：[[date,o,h,l,c,v],...] 或 {"bars":[...]}')
    ap.add_argument('--no-snapshot', action='store_true', help='不追加当日盘中快照')
    ap.add_argument('--no-zs-page', action='store_true', help='不生成「缠论中枢逐个放大」的附加页面')
    ap.add_argument('--levels', default='', help='观察价位 JSON：{"items":[{"k":"res|sup|stop|zone","p":价,"label":"图上标签","act":"做什么","why":"依据"}]}（zone 用 top/bot）')
    ap.add_argument('--view', type=int, default=250, help='默认显示最近 N 根（默认 250；60=近三月 120=近半年 0=全部）')
    a = ap.parse_args()

    sym, disp = norm_code(a.code)
    snap = None
    if a.from_json:
        bars = load_json_bars(a.from_json)
        name = a.name or os.path.splitext(os.path.basename(a.from_json))[0]
    else:
        today = date.today()
        start = a.start or (today - timedelta(days=620)).strftime('%Y%m%d')
        end = a.end or today.strftime('%Y%m%d')
        fmt = lambda x: '%s-%s-%s' % (x[:4], x[4:6], x[6:8]) if len(x) == 8 and x.isdigit() else x
        name, bars, snap = fetch_tencent(sym, fmt(start), fmt(end), a.count)
        if a.name:
            name = a.name
        if not name:
            name = disp
        if snap and not a.no_snapshot and bars[-1]['d'] != snap['d']:
            bars.append(snap)

    if len(bars) < 80:
        raise SystemExit('日K只有 %d 根，不够识别（至少 80 根）' % len(bars))

    ma5, ma10, ma20, tuo, ya, _ = detect(bars, a.warmup)
    shapes = build(bars, ma5, ma10, ma20, tuo, ya, a.warmup)
    macd = macd_build(bars)
    data = final_payload(disp, name, bars, ma5, ma10, ma20, shapes, macd)

    tpl = open(TPL, encoding='utf-8').read()
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    lvjs = ''
    if a.levels:
        lv = json.load(open(a.levels, encoding='utf-8'))
        if isinstance(lv, list):
            lv = {'items': lv}
        lvjs = 'const LVP = ' + json.dumps(lv, ensure_ascii=False, separators=(',', ':')) + ';'
    html = (tpl.replace('/*__DATA__*/', payload).replace('/*__LEVELS__*/', lvjs)
               .replace('__NAME__', name).replace('__CODE__', disp))
    if a.view != 250:
        boot_new = 'S.start = 0;' if a.view <= 0 else 'S.start = Math.max(0, N - %d);' % a.view
        html = html.replace('S.start = Math.max(0, N - 250);', boot_new)
        if a.view in (0, 60, 120, 250):
            html = html.replace('data-n="250" class="on"', 'data-n="250"')
            html = html.replace('data-n="%d">' % a.view, 'data-n="%d" class="on">' % a.view, 1)

    out = a.out or ('%s_价托价压K线图.html' % name)
    out = os.path.abspath(out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(out, 'w', encoding='utf-8').write(html)

    # ---- 缠论中枢逐个放大页（每个中枢一个独立面板） ----
    zs_out = ''
    zs_list = data['chan']['zs']
    if not a.no_zs_page and zs_list:
        zs_out = os.path.join(os.path.dirname(out), '%s_缠论%d中枢.html' % (name, len(zs_list)))
        ztpl = open(ZS_TPL, encoding='utf-8').read()
        zhtml = (ztpl.replace('/*__DATA__*/', payload)
                 .replace('__NAME__', name).replace('__CODE__', disp)
                 .replace('__ASOF__', data['asof']).replace('__NZ__', str(len(zs_list))))
        open(zs_out, 'w', encoding='utf-8').write(zhtml)

    # ---- 终端摘要（给汇报用） ----
    n = len(bars)
    print('OK %s %s  bars=%d  %s -> %s  last=%.2f (%+.2f%%)' % (
        name, disp, n, bars[0]['d'], bars[-1]['d'], bars[-1]['c'],
        (bars[-1]['c'] / bars[-2]['c'] - 1) * 100))
    print('MA5 %.2f  MA10 %.2f  MA20 %.2f' % (ma5[-1], ma10[-1], ma20[-1]))
    print('shapes=%d (价托 %d / 价压 %d)' % (len(shapes), len(tuo), len(ya)))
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
    # ---- MACD ----
    dif, dea, hist, mc = macd
    print('MACD(12,26,9): DIF %.3f  DEA %.3f  柱 %.3f (%s) | 零轴%s | 最近交叉: %s' % (
        dif[-1], dea[-1], hist[-1], '红柱' if hist[-1] >= 0 else '绿柱',
        '上方' if dif[-1] >= 0 else '下方',
        ('%s %s' % (bars[mc[-1]['i']]['d'], '金叉' if mc[-1]['kind'] == 'g' else '死叉')) if mc else '无'))
    for x in ch.get('div', [])[-4:]:
        print('  %s %s | 价 %.2f vs 前 %.2f | DIF %.2f vs %.2f | 柱面积 %.1f vs %.1f' % (
            x['type'], x['d'], x['p'], x['p0'], x['dif'], x['dif0'], x['area'], x['area0']))
    # ---- 共振区（中枢 × 价托/价压） ----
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
