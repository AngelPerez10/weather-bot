from snipe_bot.config import Settings


def test_defaults_match_spec():
    s = Settings()
    assert s.bank_usd == 1000.0
    assert s.order_usd == 25.0
    assert s.min_ask == 0.98
    assert s.max_deploy_usd == 400.0
    assert s.min_order_usd == 5.0
    assert s.poll_sec == 3.0
    assert s.fee_bps == 0.0
