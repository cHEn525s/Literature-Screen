"""CNY estimates; original USD ledger rows remain in their original units.

The legacy estimate factor is the ratio of the official Flash CNY/USD token
tariffs (2/0.3 == 8/1.2), not a bank FX rate or a statement of actual charges.
"""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

CURRENCY = 'CNY'
DEFAULT_BUDGET_CNY = '5'
LEGACY_USD_ESTIMATE_FACTOR = Decimal(20) / Decimal(3)


def micro_cny(amount, currency='USD', *, budget=False):
    if amount is None:
        return None
    value = Decimal(str(amount))
    if currency == 'USD':
        value *= LEGACY_USD_ESTIMATE_FACTOR
    elif currency != CURRENCY:
        raise ValueError('不支持的费用币种：' + str(currency))
    return int(value.to_integral_value(rounding=ROUND_FLOOR if budget else ROUND_CEILING))


def reserved_cny(row):
    row = dict(row)
    return micro_cny(row['reserved'], row.get('currency', 'USD'))


def cost_cny(row):
    row = dict(row)
    return micro_cny(row['cost'], row.get('cost_currency') or row.get('currency', 'USD'))


def financial_view(value, inherited_currency='USD'):
    """Read old task JSON safely; keep legacy field aliases for saved clients.

    New tasks carry currency=CNY. Historical documents are never rewritten by
    this view, and original price snapshots keep their original currency.
    """
    if isinstance(value, list):
        return [financial_view(x, inherited_currency) for x in value]
    if not isinstance(value, dict):
        return value
    price = value.get('price') if isinstance(value.get('price'), dict) else {}
    trace = value.get('request_trace') if isinstance(value.get('request_trace'), dict) else {}
    snapshot = trace.get('price_snapshot') if isinstance(trace.get('price_snapshot'), dict) else {}
    currency = value.get('currency') or price.get('currency') or snapshot.get('currency') or inherited_currency
    result = {k: financial_view(v, currency) for k, v in value.items()}
    money_found = False
    for key, amount in value.items():
        if key.endswith('_micro_usd') and isinstance(amount, (int, float)):
            converted = micro_cny(amount, currency, budget=key.startswith('budget'))
            result[key] = converted  # deprecated internal/saved-client alias
            result[key.replace('_usd', '_cny')] = converted
            money_found = True
    if money_found:
        result['currency'] = CURRENCY
        if currency == 'USD':
            result['legacy_estimate_conversion'] = 'official_flash_tariff_ratio_20_over_3_not_fx'
    return result
