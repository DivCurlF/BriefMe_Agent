"""只解析表格、文本、样式和腾讯元数据，不执行剪贴板 HTML。"""
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
import json
import re

from .config import LOCAL_TO_REMOTE


def css(text):
    return {k.strip().lower(): v.strip().removesuffix("!important").strip()
            for part in text.split(";") if ":" in part for k, v in [part.split(":", 1)]}


@dataclass
class Cell:
    attrs: dict
    text: str = ""
    style: dict = field(default_factory=dict)

    @property
    def height(self):
        return int(self.attrs.get("rowspan", 1))

    @property
    def width(self):
        return int(self.attrs.get("colspan", 1))

    @property
    def formula(self):
        return self.attrs.get("data-online-sheet-formula", "")

    @property
    def value(self):
        raw = self.attrs.get("data-online-value")
        if not raw:
            return self.text.strip()
        try:
            data = json.loads(raw, parse_float=str)
        except ValueError:
            return raw
        if isinstance(data, dict):
            data = data.get("v", data.get("value", data.get("rawValue")))
        if isinstance(data, (str, int, float)) and data != "":
            return str(data)
        return self.text.strip()

    @property
    def empty(self):
        return not (self.text.strip() or self.value or self.formula)


@dataclass
class Table:
    cols: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    row_attrs: list = field(default_factory=list)
    attrs: dict = field(default_factory=dict)

    def grid(self, width):
        """同一合并区域的所有坐标共享同一 Cell，保留原始锚点身份。"""
        grid = [[None] * width for _ in self.rows]
        for r, row in enumerate(self.rows):
            c = 0
            for cell in row:
                while c < width and grid[r][c] is not None:
                    c += 1
                h, w = cell.height, cell.width
                if h < 1 or w < 1 or r + h > len(grid) or c + w > width:
                    raise ValueError("复制区域合并越界或列数错误")
                for y in range(r, r + h):
                    for x in range(c, c + w):
                        if grid[y][x] is not None:
                            raise ValueError("重叠合并格")
                        grid[y][x] = cell
                c += w
            if None in grid[r]:
                raise ValueError("复制区域列数不足")
        return grid

    def project(self, drop_cols):
        """从完整 23 列表投影出排除隐藏列（如 M=12、S=18）后的 21 列可见表。"""
        drop = set(drop_cols)
        cols = [dict(a) for i, a in enumerate(self.cols) if i not in drop]
        width = len(self.cols) or (
            max((sum(c.width for c in r) for r in self.rows), default=0)
        )
        grid = self.grid(width)
        seen = set()
        rows = []
        for r in range(len(self.rows)):
            out_row = []
            c = 0
            while c < width:
                cell = grid[r][c]
                step = cell.width
                key = id(cell)
                if key not in seen:
                    seen.add(key)
                    kept = sum(1 for x in range(c, c + step) if x not in drop)
                    if kept > 0:
                        attrs = dict(cell.attrs)
                        if kept != step:
                            if kept == 1:
                                attrs.pop("colspan", None)
                            else:
                                attrs["colspan"] = str(kept)
                        out_row.append(Cell(attrs, cell.text, dict(cell.style)))
                c += step
            rows.append(out_row)
        return Table(
            cols=cols,
            rows=rows,
            row_attrs=[dict(a) for a in self.row_attrs],
            attrs=dict(self.attrs),
        )


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.table = Table()
        self.inside = self.done = self.in_style = False
        self.cell = None
        self.styles = []
        self.full = None

    def handle_comment(self, data):
        if data.strip().startswith("tdoc-full-html:"):
            if self.full is not None:
                raise ValueError("多个完整表格")
            self.full = unescape(data.strip().split(":", 1)[1])

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "style":
            self.in_style = True
        elif tag == "table":
            if self.inside or self.done:
                raise ValueError("只允许单个表格")
            self.inside = True
            self.table.attrs = a
        elif self.inside:
            if tag == "col":
                n = int(a.get("span", 1))
                if not 1 <= n <= 23:
                    raise ValueError("列跨度异常")
                self.table.cols.extend([a] * n)
            elif tag == "tr":
                self.table.row_attrs.append(a)
                self.table.rows.append([])
            elif tag in ("td", "th"):
                if not self.table.rows:
                    raise ValueError("复制区域缺少行标记")
                self.cell = Cell(a)
                self.table.rows[-1].append(self.cell)
            elif tag == "br" and self.cell:
                self.cell.text += "\n"

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False
        elif tag in ("td", "th"):
            self.cell = None
        elif tag == "table":
            self.inside = False
            self.done = True

    def handle_data(self, data):
        if self.in_style:
            self.styles.append(data)
        elif self.cell:
            self.cell.text += data

    def parse(self, raw, count, *, allow_trailing_trim=False):
        self.feed(raw)
        self.close()
        table = self.table
        actual = len(table.rows)
        if not self.done:
            raise ValueError(f"复制结果缺少完整表格（预期 {count} 行）")
        if actual > count:
            raise ValueError(
                f"复制行数超出预期（预期 {count} 行、实际 {actual} 行），"
                "选区边界可能落在合并单元格内（请检查末日是否存在清空内容但未取消合并或未删除的空行）"
            )
        if (not allow_trailing_trim and actual != count) or (allow_trailing_trim and actual < 1):
            raise ValueError(f"复制行数与预期 {count} 不符（实际 {actual} 行），可能存在活动筛选或隐藏行")
        classes = {}
        for selectors, body in re.findall(r"([^{}]*)\{([^{}]*)\}", "".join(self.styles)):
            for selector in selectors.split(","):
                m = re.search(r"\.([\w-]+)\s*$", selector)
                if m:
                    classes.setdefault(m[1], {}).update(css(body))

        def style(a):
            result = {}
            for name in a.get("class", "").split():
                result.update(classes.get(name, {}))
            result.update(css(a.get("style", "")))
            return result

        for a in [table.attrs, *table.cols, *table.row_attrs]:
            a["style"] = ";".join(f"{k}:{v}" for k, v in style(a).items())
        for a, row in zip(table.row_attrs, table.rows):
            st = style(a)
            if (any("hiddenrow" in key.replace("-", "") or key in ("hidden", "rowhidden") for key in a)
                    or st.get("display") == "none" or st.get("visibility") in ("hidden", "collapse")
                    or re.fullmatch(r"0(?:px|pt)?", st.get("height", a.get("height", "")))):
                raise ValueError("检测到活动筛选或隐藏行")
            for cell in row:
                cell.style = style(cell.attrs)
        return table


@dataclass
class Copied:
    visible: Table
    full: Table
    cells: list


def parse_copy_html(raw, expected_rows, *, inlet=True, header=False, column_only=False,
                    allow_trailing_trim=False):
    parser = _Parser()
    visible = parser.parse(raw, expected_rows, allow_trailing_trim=allow_trailing_trim)
    unhidden_inlet = inlet and not parser.full and len(visible.cols) == 23
    if inlet and not parser.full and not unhidden_inlet:
        raise ValueError("缺少 tdoc-full-html，无法核实 M/S")
    full = _Parser().parse(parser.full, expected_rows, allow_trailing_trim=allow_trailing_trim) if parser.full else visible
    width = 23 if inlet else (1 if column_only else 14)
    hidden = {i for i, a in enumerate(full.cols) if "hiddencol" in a or "hidden" in a}
    if inlet:
        if len(full.cols) != 23 or (hidden != set() if unhidden_inlet else hidden != {12, 18}):
            raise ValueError("M/S 隐藏列结构不符")
    elif hidden:
        raise ValueError("outlet 存在隐藏列")
    cells = full.grid(width)
    if unhidden_inlet:
        visible = full.project({12, 18})
    outer = visible.grid(21 if inlet else width)
    if inlet and not header:
        for row, shown in zip(cells, outer):
            if any(not row[i].empty or row[i].width != 1 or row[i].height != 1 for i in (12, 18)):
                raise ValueError("M/S 隐藏列含数据或合并")
            for local, remote in enumerate(LOCAL_TO_REMOTE):
                a, b = shown[local], row[remote]
                if (a.text.strip(), a.height, a.width) != (b.text.strip(), b.height, b.width):
                    raise ValueError("可见表与完整表内容或合并不一致")
    return Copied(visible, full, cells)
