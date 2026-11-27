"""Exact, case-sensitive unit identity for dictionaries, standards and imports."""
import re


def normalize_unit(value):
    symbol = str(value or '').strip().replace('％', '%')
    symbol = re.sub(r'\s*([/·])\s*', r'\1', symbol)
    symbol = re.sub(r'(^|[/· .(])[µμ](?=[A-Za-z])', r'\1u', symbol)
    # These are alternative notations for counts per litre. Do not remove a
    # multiplication sign or collapse spaces in an arbitrary compound unit.
    counts = re.fullmatch(r'(?:×\s*)?10(?:\^(9|12)|(⁹|¹²))/L', symbol)
    if counts:
        exponent = counts[1] or {'⁹': '9', '¹²': '12'}[counts[2]]
        return f'10^{exponent}/L'
    return symbol


def match_unit_record(records, symbol, uid=''):
    """Use a stable UID when present, otherwise disambiguate legacy aliases."""
    key = normalize_unit(symbol)
    equivalent = []
    for row in records:
        row_key = normalize_unit(row['symbol'])
        if uid and row.get('uid') == uid:
            if row_key != key:
                raise ValueError('单位标识与单位符号不一致，请核对导出资料。')
            if row.get('is_disabled'):
                raise ValueError('单位已停用，请先在基础资料中核对。')
            return row
        if row_key == key:
            equivalent.append(row)
    active = [row for row in equivalent if not row.get('is_disabled')]
    if len(active) > 1:
        exact = [row for row in active if row['symbol'] == str(symbol).strip()]
        if len(exact) != 1:
            raise ValueError('有多个等价写法的已登记单位，请选择具体单位或填写单位标识。')
        return exact[0]
    if active:
        return active[0]
    if equivalent:
        raise ValueError('单位已停用，请先在基础资料中核对。')
    return None
