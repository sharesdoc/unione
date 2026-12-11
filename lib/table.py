"""按显示宽度对齐的纯文本表格渲染。

bash 的 printf %-20s 按"字符数"补空格，中文占两列宽，所以列永远对不齐。
这里用 unicodedata.east_asian_width 判断宽字符，按实际显示宽度补齐。
"""

import unicodedata

def _width(text):
    """返回字符串在等宽终端里的显示宽度（全角、宽字符算 2）。"""
    total = 0
    for ch in str(text):
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def display_width(text):
    """公开的显示宽度函数（同 _width），供命令行等需要自行拼列的场景复用。"""
    return _width(text)


def render(headers, rows, aligns=None):
    """渲染表格。

    headers: 表头文字列表
    rows:    每行一个列表，元素会被转成字符串
    aligns:  每列对齐方式，"left" 或 "right"，缺省全部左对齐
    """
    cols = len(headers)
    aligns = aligns or ["left"] * cols

    widths = [_width(h) for h in headers]
    for row in rows:
        for i in range(cols):
            widths[i] = max(widths[i], _width(row[i]))

    lines = []
    for index, row in enumerate([headers] + rows):
        cells = []
        for i in range(cols):
            cell = str(row[i])
            gap = widths[i] - _width(cell)
            if gap < 0:
                gap = 0
            if aligns[i] == "right":
                cells.append(" " * gap + cell)
            else:
                cells.append(cell + " " * gap)
        lines.append("  ".join(cells).rstrip())

    # 表头下加一条分隔线，便于区分
    rule = "  ".join("-" * widths[i] for i in range(cols))
    lines.insert(1, rule.rstrip())
    return "\n".join(lines)
