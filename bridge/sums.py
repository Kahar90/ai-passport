"""Exact numbers in answers.

A model adds up long columns badly and still sounds sure. So it writes the
calculation as ``[[4*8+6*8]]``, or ``[[sum(Cost; Service=EC2; distinct)]]`` over
the table that the user selected, and Passport works out the result here.
"""

from __future__ import annotations

import ast
import csv
import operator
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MAX_CALCULATION_CHARS = 20000
_CALCULATION = re.compile(r"\[\[(.+?)\]\]", re.S)
# The model's plan comes first. A <work> further on can be the user's own text.
_WORK = re.compile(r"\A\s*<work>.*?(?:</work>\s*|\Z)", re.S | re.I)
_CALL = re.compile(r"\b(sum|count|avg|min|max)\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)", re.I)
_FILTER = re.compile(r"^(.+?)\s*(!=|>=|<=|=|~|>|<)\s*(.*)$", re.S)
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]+`", re.S)
_NUMBER = re.compile(r"-?\d[\d.,'\u00a0 ]*")
_LEADING_MINUS = re.compile(r"^[^\d]*-")
_TRAILING_MINUS = re.compile(r"\d\s*-\s*$")
_PERCENT_AFTER = re.compile(r"\s*%")
_UNPARSED = object()


@dataclass(frozen=True)
class Table:
    header: Tuple[str, ...]
    rows: Tuple[Tuple[str, ...], ...]

    def column(self, name: str) -> int:
        wanted = _key(name)
        names = [_key(title) for title in self.header]
        for same in (lambda text: text, lambda text: re.sub(r"\W", "", text)):
            if [same(title) for title in names].count(same(wanted)) == 1:
                return [same(title) for title in names].index(same(wanted))
        raise ValueError(f"no column {name}")


@lru_cache(maxsize=4096)
def _key(text: str) -> str:
    return " ".join(text.strip().strip("\"'“”").split()).casefold()


def read_table(text: str) -> Optional[Table]:
    """The selected text as a table, when every line has the header's columns."""

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 4:
        return None
    for mark in ("\t", ";", ",", "|"):
        if mark not in lines[0]:
            continue
        try:
            rows = [[cell.strip() for cell in row] for row in csv.reader(lines, delimiter=mark)]
        except csv.Error:
            continue
        width = len(rows[0])
        for row in rows:
            while len(row) > width and not row[-1]:
                row.pop()
        fits = [row for row in rows if len(row) == width]
        notes = [row for row in rows[1:] if len(row) != width and sum(1 for cell in row if cell) <= 1]
        if width < 2 or len(fits) < (len(rows) - len(notes)) * 0.9 or len({_key(name) for name in rows[0]}) < width:
            continue
        if any(len(row) > width for row in rows):
            continue
        # A short row lost its empty cells at the end, and one with a single cell is a note.
        body = tuple(
            tuple(row) + ("",) * (width - len(row))
            for row in rows[1:]
            if (len(row) == width or sum(1 for cell in row if cell) > 1)
            and not all(re.fullmatch(r":?-*:?", cell) for cell in row)  # Markdown's |---|---|
        )
        return Table(tuple(rows[0]), body)
    return None


def _parsed_table(selected: str, table: Any) -> Optional[Table]:
    if table is not _UNPARSED:
        return table
    return read_table(selected) if selected else None


def _digits(cell: str) -> str:
    match = _NUMBER.search(cell)
    return re.sub(r"['\u00a0 ]", "", match.group()).rstrip(".,") if match else ""


def _grouping(texts: Sequence[str]) -> str:
    """The mark that groups thousands in these amounts, when they show it."""

    marks = {
        mark
        for mark, other in ((".", ","), (",", "."))
        if any(
            text.count(mark) > 1 or (mark in text and other in text and text.rfind(mark) < text.rfind(other))
            for text in texts
        )
    }
    return marks.pop() if len(marks) == 1 else ""


def _wrapped_amount(cell: str, token: str) -> bool:
    """True when ``token`` sits inside parentheses with up to four pad chars."""

    if not token or "(" not in cell or ")" not in cell:
        return False
    start = 0
    while True:
        left = cell.find("(", start)
        if left < 0:
            return False
        right = cell.find(")", left + 1)
        if right < 0:
            return False
        inner = cell[left + 1 : right]
        at = inner.find(token)
        while at >= 0:
            before = inner[:at]
            after = inner[at + len(token) :]
            if (
                len(before) <= 4
                and len(after) <= 4
                and all(not char.isdecimal() and char not in "()" for char in before)
                and all(not char.isdecimal() and char not in "()" for char in after)
            ):
                return True
            at = inner.find(token, at + 1)
        start = left + 1


# Cells that say there is no amount, as opposed to text such as TBD where one is missing.
_NOT_AN_AMOUNT = {"", "-", "\u2013", "\u2014", "n/a", "na", "none", "nil"}
_CURRENCY = r"(cur|ccy|currency|mata uang|valuta)\b"
_DOT_THOUSANDS = r"-?[1-9]\d{0,2}(\.\d{3})+(,\d+)?"
_COMMA_DECIMAL = r"-?0,\d+|-?\d+,(\d{1,2}|\d{4,})"


def _numbers(cells: Sequence[str], alike: Sequence[Sequence[str]] = ()) -> List[Optional[Decimal]]:
    """Read amounts such as 1,204.11 and 1.204.110.

    210.400 can be either. Then the cells in ``alike`` decide: the column in rows
    that share something with these, such as the currency, and last the whole column."""

    cells = [cell.replace("\u2212", "-").replace("\u2013", "-") for cell in cells]
    texts = [_digits(cell) for cell in cells]
    group = _grouping(texts)
    commas = [text for text in texts if "," in text]
    dots = [text for text in texts if "." in text]
    thousands = dots and all(re.fullmatch(_DOT_THOUSANDS, text) for text in dots)
    if not group and commas and all(re.fullmatch(r"-?[1-9]\d{0,2}(,\d{3})+", text) for text in commas):
        if thousands:
            raise ValueError(
                f"{commas[0]} and {dots[0]} can each mean a thousand or a decimal. Write the numbers "
                "out and say which one you took"
            )
        group = ","
    # Rows picked by a filter such as Cur=USD decide how 210.400 reads, or the column without one.
    # Rows outside the filter can be another currency, so they never decide.
    if not group and thousands:
        deciding = [texts] + [[_digits(cell) for cell in near] for near in (alike[:-1] if len(alike) > 1 else alike)]
        if any(_grouping(near) == "." or any(re.fullmatch(_COMMA_DECIMAL, text) for text in near) for near in deciding):
            group = "."
        elif not any(re.fullmatch(r"-?\d*\.(\d{1,2}|\d{4,})", text) for near in deciding for text in near):
            raise ValueError(
                f"{dots[0]} can mean {dots[0].replace('.', '')} or a decimal and nothing else in these rows "
                "says which. Write the numbers out and say which one you took"
            )
    values: List[Optional[Decimal]] = []
    for text, cell in zip(texts, cells):
        if group:
            text = text.replace(group, "")
        elif "," in text and "." in text:
            text = text.replace("," if text.rfind(",") < text.rfind(".") else ".", "")
        elif text.count(".") > 1 or text.count(",") > 1:
            text = text.replace(".", "").replace(",", "")
        try:
            value = Decimal(text.replace(",", ".")) if text else None
        except InvalidOperation:
            value = None
        # -$1,204.50, $(1,204.50) and 1,204.50- are negative too, and 10% is 0.10.
        amount = _NUMBER.search(cell)
        if value is not None and value > 0 and amount and (
            _LEADING_MINUS.match(cell)
            or _wrapped_amount(cell, amount.group().strip())
            or _TRAILING_MINUS.search(cell)
        ):
            value = -value
        if value is not None and amount and _PERCENT_AFTER.match(cell, amount.end()):
            value /= 100
        values.append(value)
    return values


_COMPARE: Dict[str, Callable[[Decimal, Decimal], bool]] = {
    ">": operator.gt, "<": operator.lt, ">=": operator.ge, "<=": operator.le,
}


def _alike(table: Table, parts: Sequence[str]) -> List[List[Tuple[str, ...]]]:
    """Rows that write their amounts alike: those the =, != and ~ filters pick, those in the
    same currency, and last the whole table."""

    picking = [part for part in parts if (_FILTER.match(part.strip()) or [""] * 3)[2] in ("=", "!=", "~")]
    equal = [part for part in picking if _FILTER.match(part.strip())[2] == "="]
    money = [part for part in equal if re.match(_CURRENCY, _key(_FILTER.match(part.strip())[1])) or re.fullmatch(
        r"\s*[A-Z]{3}\s*", _FILTER.match(part.strip())[3]
    )]
    return ([_rows(table, picking)] if picking else []) + ([_rows(table, money)] if money else []) + [list(table.rows)]


def _rows(table: Table, parts: Sequence[str]) -> List[Tuple[str, ...]]:
    """The rows that pass every filter. Two wanted values for one column mean either."""

    rows = list(table.rows)
    # Comparisons go last, so they read only amounts the other filters kept.
    parts = sorted(parts, key=lambda part: (_FILTER.match(part.strip()) or [""] * 3)[2] in _COMPARE)
    wanted_by_column: Dict[int, set] = {}
    for part in parts:
        match = _FILTER.match(part.strip())
        if match is not None and match[2] == "=":
            wanted_by_column.setdefault(table.column(match[1]), set()).add(_key(match[3]))
    for part in parts:
        if _key(part) == "distinct":
            rows = list(dict.fromkeys(rows))
            continue
        match = _FILTER.match(part.strip())
        if match is None:
            raise ValueError(f"no filter {part}")
        index, sign, wanted = table.column(match[1]), match[2], match[3]
        if sign in _COMPARE:
            near = [[row[index] for row in some] for some in _alike(table, parts)]
            plain = re.fullmatch(r"\s*-?\d+(?:\.(?!\d{3}\s*$)\d+)?\s*", wanted)
            limit = Decimal(wanted.strip()) if plain else _numbers([wanted], near)[0]
            values = _numbers([row[index] for row in rows], near)
            if limit is None:
                raise ValueError(f"no number {wanted}")
            rows = [row for row, value in zip(rows, values) if value is not None and _COMPARE[sign](value, limit)]
        else:
            key = _key(wanted)
            present = {_key(row[index]) for row in table.rows}
            if sign in ("=", "~", "!=") and not any(key in cell if sign == "~" else cell == key for cell in present):
                shown = ", ".join(sorted(present)[:12])
                raise ValueError(f"no {table.header[index]} is {wanted}; it has {shown}")
            tests = {
                "~": lambda cell: key in cell,
                "!=": lambda cell: cell != key,
                "=": lambda cell: cell in wanted_by_column[index],
            }
            rows = [row for row in rows if tests[sign](_key(row[index]))]
    return rows


def _product(table: Table, text: str) -> List[Tuple[str, object]]:
    """The factors of a value per row, such as ``Quantity*Unit price*12``."""

    try:
        return [("*", table.column(text))]
    except ValueError:
        pieces = re.split(r"\s*([*/×÷])\s*", text.strip())
    factors: List[Tuple[str, object]] = []
    for sign, piece in zip(["*"] + pieces[1::2], pieces[::2]):
        number = re.fullmatch(r"\d+(?:\.\d+)?", piece)
        factors.append(("/" if sign in "/÷" else "*", Decimal(piece) if number else table.column(piece)))
    return factors


def _call(name: str, inside: str, table: Optional[Table]) -> Decimal:
    if table is None:
        raise ValueError("no table")
    parts = [part for part in inside.split(";") if part.strip()]
    if name == "count":
        return Decimal(len(_rows(table, parts)))
    if not parts:
        raise ValueError("no column")
    factors = _product(table, parts[0])
    rows = _rows(table, parts[1:])
    near = _alike(table, parts[1:])
    per_row: List[Optional[Decimal]] = [Decimal(1)] * len(rows)
    for sign, factor in factors:
        if isinstance(factor, Decimal):
            column: List[Optional[Decimal]] = [factor] * len(rows)
        else:
            column = _numbers([row[factor] for row in rows], [[row[factor] for row in some] for some in near])
            for row, value in zip(rows, column):
                if value is None and _key(row[factor]) not in _NOT_AN_AMOUNT:
                    raise ValueError(f"{row[0]} has {row[factor]} for {table.header[factor]}, which is not a number")
        per_row = [
            None if one is None or other is None else (one / other if sign == "/" else one * other)
            for one, other in zip(per_row, column)
        ]
    values = [value for value in per_row if value is not None]
    if not values:
        if name == "sum" and not rows:
            return Decimal(0)
        raise ValueError("no numbers")
    total = sum(values, Decimal(0))
    return {"sum": total, "avg": total / len(values), "min": min(values), "max": max(values)}[name]


_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
}


def _value(node: ast.AST, source: str) -> Decimal:
    if isinstance(node, ast.Expression):
        return _value(node.body, source)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return Decimal(ast.get_source_segment(source, node) or "")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _value(node.operand, source)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_value(node.left, source), _value(node.right, source))
    raise ValueError("not a calculation")


def calculate(text: str, table: Optional[Table] = None) -> Decimal:
    if len(text) > MAX_CALCULATION_CHARS:
        raise ValueError("calculation is too long")
    text = _CALL.sub(lambda match: f"({_call(match[1].lower(), match[2], table)})", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text).replace("×", "*").replace("÷", "/")
    text = " ".join(text.split())
    return _value(ast.parse(text, mode="eval"), text)


def _written(value: Decimal) -> str:
    places = 2 if abs(value) >= 1 or value == 0 else 4
    # Half up, the way a spreadsheet rounds, so 2.125 shows as 2.13.
    rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    if rounded == 0 and value != 0:
        return f"{value.quantize(Decimal(1).scaleb(value.adjusted() - 2), rounding=ROUND_HALF_UP).normalize():f}"
    if rounded == rounded.to_integral_value():
        return f"{rounded.to_integral_value():,}"
    return f"{rounded:,}" if places == 2 else f"{rounded.normalize():f}"


_GROUP = "passport group"
MAX_GROUPS = 60


def _grouped(text: str, table: Optional[Table]) -> List[Tuple[str, Decimal]]:
    """The calculation for each value of the column in ``by column``, the largest result first.
    Nothing without a ``by``."""

    columns: List[int] = []

    def with_group(match: "re.Match[str]") -> str:
        parts = [part.strip() for part in match[2].split(";")]
        for index, part in enumerate(parts):
            if table is not None and part.lower().startswith("by "):
                columns.append(table.column(part[3:]))
                parts[index] = f"{_GROUP}=\0"
        return f"{match[1]}({'; '.join(parts)})"

    text = _CALL.sub(with_group, text)
    if not columns or table is None:
        return []
    if len(set(columns)) > 1:
        raise ValueError("more than one column after by")
    column = columns[0]
    labels: Dict[str, str] = {}
    for row in table.rows:
        labels.setdefault(_key(row[column]), row[column])
    if len(labels) > MAX_GROUPS:
        raise ValueError(f"by works for at most {MAX_GROUPS} different values")
    number = {key: str(index) for index, key in enumerate(labels)}
    marked = Table(
        (*table.header, _GROUP), tuple((*row, number[_key(row[column])]) for row in table.rows)
    )
    found = []
    for key, label in labels.items():
        one = text.replace("\0", number[key])
        # A group that the filters leave empty, such as Total with Service!=Total, isn't one.
        calls = [[part for part in match[2].split(";") if part.strip()] for match in _CALL.finditer(one)]
        if any(_rows(marked, parts if match[1].lower() == "count" else parts[1:]) for match, parts in zip(_CALL.finditer(one), calls)):
            found.append((label or "empty", calculate(one, marked)))
    return sorted(found, key=lambda item: -item[1])


def _worked_out(text: str, table: Optional[Table], plain: bool = False) -> str:
    """The result as written, without thousands separators when ``plain``."""

    write = (lambda value: _written(value).replace(",", "")) if plain else _written
    groups = _grouped(text, table)
    if groups:
        return "; ".join(f"{label}: {write(value)}" for label, value in groups)
    return write(calculate(text, table))


HAND_LIST_ROWS = 12
HAND_LIST_NUMBERS = 5
_CHAIN = re.compile(r"\(?\d[\d.,]*\)?(?:\s*[-+*/]\s*\(?\d[\d.,]*\)?){3,}")


def _copied(text: str, table: Table) -> int:
    """How many numbers in a calculation are copied out of the table's cells.

    Copying a long table's amounts by hand skips or repeats a row now and then."""

    cells = {re.sub(r"\D", "", _digits(cell)) for row in table.rows for cell in row}
    return sum(
        1 for number in re.findall(r"\d[\d.,]*", text)
        if len(re.sub(r"\D", "", number)) >= 3 and re.sub(r"\D", "", number) in cells
    )


_FAILURES = (ValueError, SyntaxError, ArithmeticError, RecursionError, MemoryError)


def problem(answer: str, selected: str = "", *, table: Any = _UNPARSED) -> str:
    """What to tell the model about calculations over the table that can't be worked out."""

    table = _parsed_table(selected, table)
    failed = []
    answer = _WORK.sub("", answer)
    if table is not None and len(table.rows) > HAND_LIST_ROWS:
        written = [match[1] for match in _CALCULATION.finditer(answer) if not _CALL.search(match[1])]
        bare = _CHAIN.findall(_CALCULATION.sub("", answer))
        if any(_copied(text, table) >= HAND_LIST_NUMBERS for text in written + bare):
            return (
                "Your last try copied amounts out of my table by hand, which skips or repeats rows. "
                "Write sum, count, avg, min or max with column names and filters instead, such as "
                "[[sum(Cost; Service=EC2; distinct)]]."
            )
    for match in _CALCULATION.finditer(answer):
        if not _CALL.search(match[1]):
            continue
        try:
            _worked_out(match[1], table)
        except _FAILURES as error:
            failed.append(f"[[{match[1].strip()[:200]}]]: {str(error)[:80]}")
    if not failed:
        return ""
    return (
        "Your last try had calculations that can't be worked out: " + "; ".join(failed[:4])
        + ". Use column names exactly as listed, or write the numbers out, such as [[4*8+6*8]]."
    )


_COMPARES = re.compile(
    r"\b(?:most|least|more|less|fewer|highest|lowest|higher|lower|biggest|bigger|largest|larger|smallest|smaller|"
    r"cheap(?:er|est)?|expensive|costl(?:y|ier|iest)|top|rank(?:ed|ing)?|compar(?:e|ed|ison)|versus|vs|than|better|"
    r"worth|exceeds?|enough|fits?|within|over budget|break[- ]?even|which|"
    r"paling|lebih|ter(?:besar|kecil|mahal|murah|tinggi|rendah|banyak|sedikit)|banding\w*|mana|cukup)\b",
    re.I,
)


def compares(instruction: str) -> bool:
    """True when the answer depends on which calculated number is larger."""

    return bool(_COMPARES.search(instruction))


def results(answer: str, selected: str = "", *, table: Any = _UNPARSED) -> str:
    """The calculations of a first try with their results, for an answer that compares them.

    The model writes a calculation before it knows the result, so a first try can only
    guess which one is the largest."""

    table = _parsed_table(selected, table)
    found: Dict[str, str] = {}
    for match in _CALCULATION.finditer(answer):
        try:
            found[match[1].strip()] = _worked_out(match[1], table)
        except _FAILURES:
            continue
    if not found:
        return ""
    worked_out = "\n".join(f"{text} = {value}" for text, value in list(found.items())[:60])
    return (
        f"I worked out the calculations of your first try:\n{worked_out}\nUse these results as plain numbers. "
        "Compare them to decide, also when your first try said something else. If you need a number that "
        "isn't here, write its calculation in double square brackets."
    )


def settle(
    answer: str, selected: str = "", plain: bool = False, *, table: Any = _UNPARSED
) -> str:
    """Leave out the model's plan and put the result in place of every calculation.
    One that can't be worked out stays readable as it was written, without the marks.

    ``plain`` leaves out the thousands separators, for text that goes back into the document,
    and raises ValueError for a calculation that can't be worked out instead of writing it there."""

    if not selected.lstrip().lower().startswith("<work>") or answer.lower().count("<work>") > selected.lower().count("<work>"):
        finished = _WORK.sub("", answer).strip("\n")
        if not finished and plain:
            raise ValueError("the reply is only a plan")
        answer = finished or answer.replace("<work>", "").replace("</work>", "").strip()
    if "[[" not in answer:
        return answer
    table = _parsed_table(selected, table)
    code = [span.span() for span in _CODE.finditer(answer)]

    def result(match: "re.Match[str]") -> str:
        if (selected and match[0] in selected) or any(start <= match.start() < end for start, end in code):
            return match[0]
        try:
            written = _worked_out(match[1], table, plain)
        except _FAILURES as error:
            if plain:
                raise ValueError(f"can't work out {match[0][:80]}") from error
            return "(couldn't calculate)" if _CALL.search(match[1]) else match[1].strip()
        return written

    return _CALCULATION.sub(result, answer)


def hint(selected: str, comparing: bool = False, *, table: Any = _UNPARSED) -> str:
    """Tell the model how to leave the arithmetic to Passport."""

    table = _parsed_table(selected, table)
    text = (
        "Whether you answer or replace my selection, never work out a number in your head, because "
        "you often get it wrong. Write each calculated number, also the first one in a sentence, as its "
        "calculation in double square brackets. Passport puts the exact result there, so “The total is "
        "[[4*8+6*8]] vCPUs.” is complete. Use only plain numbers and + - * / in the brackets, without "
        "units or thousands separators. Start with a short plan between <work> and </work>, which I "
        "don't see: which numbers count, how often each one counts, such as a quantity or 730 hours in "
        "a month, and the calculation. After it, write only the finished text, without second thoughts."
    )
    if comparing:
        text += (
            " This question compares numbers, and you only learn the results when I send them to you. So "
            "in your plan write the calculation for every candidate, such as every value of a column, also "
            "the ones that look small."
        )
    if table is None:
        return text
    return text + (
        " My selection is a table. For a total, count, average, smallest or largest value over its "
        "rows, write [[sum(column; filter; filter)]], or count, avg, min or max, instead of listing the "
        "numbers. If a row has a quantity, such as Qty, Nodes or Servers, the other numbers in it are usually "
        "for one item, so multiply it in, such as [[sum(Quantity*Unit price)]] or [[sum(Nodes*vCPU)]]. A filter is column=value, column!=value, column~part of the value or column>number, "
        "and the word distinct skips rows that are exact duplicates. Leave out rows that total or "
        "note on the others, such as [[sum(Cost; Item!=Total)]]. For example "
        "[[sum(Cost; Service=EC2; Currency=IDR; distinct)/16000]]. Filter by unit or currency, so "
        "that you never add up different ones. To compare groups, add by and a column, and every value "
        "of that column gets its own result with the largest first, such as "
        "[[sum(Cost; Currency=USD; distinct; by Service)+sum(Cost; Currency=IDR; distinct; by Service)/16000]]. "
        "Which service costs the most is a question about these totals, not about one row. The columns are "
        + ", ".join(f"“{name[:60]}”" for name in table.header[:40])
    )


__all__ = ["Table", "calculate", "compares", "hint", "problem", "read_table", "results", "settle"]
