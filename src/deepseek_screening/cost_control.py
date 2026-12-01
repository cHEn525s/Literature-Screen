from decimal import Decimal, ROUND_CEILING, InvalidOperation


def validate_batch_budget(value, plan=None):
    """Use the user's explicit CNY ceiling for this previewed workbench batch."""
    try:
        budget = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('请输入有效的人民币费用上限') from None
    if not budget.is_finite() or budget <= 0:
        raise ValueError('本批费用上限须为大于0的人民币金额')
    if plan is not None:
        reserve = plan['worst_case_micro_usd']
        hold = plan.get('billing_hold_micro_usd', 0)
        required = Decimal(reserve+hold)/1000000
        if budget < required:
            minimum = required.quantize(Decimal('0.01'), rounding=ROUND_CEILING)
            raise ValueError(f'费用上限不足：新请求预留 ¥{reserve/1e6:.6f}，待核占用 ¥{hold/1e6:.6f}，'
                             f'合计 ¥{required:.6f}。请将本批费用上限至少设为 ¥{minimum:.2f}，或减少本批文献。')
    return budget

def micro_cost(input_tokens, output_tokens, price):
    if input_tokens<0 or output_tokens<0: raise ValueError('invalid token count')
    return int((Decimal(input_tokens)*Decimal(str(price['input_per_million']))+
                Decimal(output_tokens)*Decimal(str(price['output_per_million']))).to_integral_value(rounding=ROUND_CEILING))

def validate_config(config, price):
    if config['model']!='deepseek-flash' or config['base_url']!='https://api.deepseek.com':
        raise ValueError('fixed official model/endpoint required')
    if config['thinking'] not in ('enabled','disabled') or config['reasoning_effort'] not in ('low','high','max'):
        raise ValueError('explicit thinking settings required')
    if config['concurrency']!=1 or not 1<=config['max_requests_per_record']<=3:
        raise ValueError('v1 concurrency=1 and record request limit<=3')
    if not 256<=config['max_tokens']<=32768: raise ValueError('output bound invalid')
    # Local rates estimate the batch budget; verification dates do not gate execution.
    if price.get('model')!='deepseek-flash' or price.get('currency')!='CNY':
        raise ValueError('model/currency mismatch in local cost estimate')
    rates = [Decimal(str(price[key])) for key in ('input_per_million', 'output_per_million')]
    if any(not rate.is_finite() or rate <= 0 for rate in rates):
        raise ValueError('invalid price')
