# -*- coding: utf-8 -*-
"""把多只标的的主图 + 缠论中枢放大页合并成「一个窗口」的汇总看板（单文件，可单独拷走）。

用法：
  python build_dashboard.py --out 三只标的_汇总看板.html 金丹科技_价托价压K线图.html 思看科技_价托价压K线图.html 兆易创新_价托价压K线图.html

合并方式：每个子页整份 HTML 以 JSON 字符串内嵌（`<` 转义成 \\u003c，防止 </script> 提前闭合），
点标签时用 iframe srcdoc 懒加载——各子页的全局变量、DOM id 互不干扰，
所以子页怎么改都不会和合并页打架；子页更新后重跑本脚本覆盖同一个看板文件即可。

主图对应的中枢放大页按文件名自动找：同目录下 `<名称>_缠论*中枢.html`（取最新的一个）。
"""
import argparse
import glob
import io
import json
import os
import re
import sys

if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL = os.path.join(ROOT, 'assets', 'dashboard_template.html')
DEFAULT_TITLE = '庄拉拉 · 汇总看板'


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def _payload(html, path):
    """从主图 HTML 里解析 const D = {...}; 取 名称 / 代码 / 日期 / 最新收盘 / 涨跌"""
    m = re.search(r'const D = (\{.*?\});', html, re.S)
    if not m:
        raise SystemExit('找不到数据负载（const D）: %s' % path)
    try:
        d = json.loads(m.group(1))
        last = d['last']
        return dict(name=d.get('name') or os.path.basename(path),
                    code=d.get('code') or '',
                    asof=d.get('asof') or '',
                    px=float(last['c']), chg=float(last['chg']))
    except Exception as e:
        raise SystemExit('数据负载解析失败 %s: %s' % (path, e))


def _zs_page(main_path):
    """同目录下找 <名称>_缠论*中枢.html（多个取文件名排序最后一个）"""
    d = os.path.dirname(main_path)
    stem = re.sub(r'_价托价压K线图\.html$', '', os.path.basename(main_path))
    hits = sorted(glob.glob(os.path.join(d, stem + '_缠论*中枢.html')))
    return hits[-1] if hits else None


def main():
    ap = argparse.ArgumentParser(description='把多只标的的 K 线主图 + 中枢放大页合并成一个汇总看板（单文件）')
    ap.add_argument('mains', nargs='+', help='各标的的主图 HTML（顺序即顶栏标签顺序）')
    ap.add_argument('--out', required=True, help='输出看板 HTML 路径')
    ap.add_argument('--title', default=DEFAULT_TITLE, help='看板标题')
    a = ap.parse_args()

    pages, items, asofs = {}, [], []
    for i, p in enumerate(a.mains):
        p = os.path.abspath(p)
        if not os.path.exists(p):
            raise SystemExit('文件不存在: %s' % p)
        html = _read(p)
        meta = _payload(html, p)

        key = 'm%d' % i
        pages[key] = html
        item = dict(key=key, name=meta['name'], code=meta['code'], px=meta['px'], chg=meta['chg'],
                    views=[dict(key=key, label='K线主图')])

        zp = _zs_page(p)
        if zp:
            pages['z%d' % i] = _read(zp)
            item['views'].append(dict(key='z%d' % i, label='缠论中枢放大'))
        items.append(item)
        asofs.append(meta['asof'])
        print('  %s %s | 收 %.2f (%+.2f%%) | 截至 %s | 中枢页: %s' % (
            meta['name'], meta['code'], meta['px'], meta['chg'], meta['asof'],
            os.path.basename(zp) if zp else '（无）'))

    if not items:
        raise SystemExit('没有可合并的主图')

    asof = max(x for x in asofs if x) if any(asofs) else ''
    meta_js = json.dumps(dict(title=a.title, asof=asof, items=items), ensure_ascii=False)
    pages_js = json.dumps(pages, ensure_ascii=False).replace('<', '\\u003c')

    tpl = _read(TPL)
    for ph, val in (('__TITLE__', a.title), ('__ASOF__', asof), ('__META__', meta_js), ('__PAGES__', pages_js)):
        if ph not in tpl:
            raise SystemExit('模板缺少占位符 %s' % ph)
        tpl = tpl.replace(ph, val)

    out = os.path.abspath(a.out)
    with io.open(out, 'w', encoding='utf-8') as f:
        f.write(tpl)
    size_mb = os.path.getsize(out) / 1024.0 / 1024.0
    print('已生成看板: %s（%.2f MB，%d 个标的 / %d 个子页）' % (out, size_mb, len(items), len(pages)))


if __name__ == '__main__':
    main()
