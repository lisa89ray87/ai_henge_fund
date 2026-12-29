"""Regression test: unmatched broker positions must never be closed blindly."""
from unittest.mock import Mock

from ai_henge_fund.paper_trading.moomoo_lifecycle import MoomooPaperTradeLifecycle


def test_force_flat_unmatched_broker_position_refuses_blind_close(capsys):
    lifecycle = MoomooPaperTradeLifecycle.__new__(MoomooPaperTradeLifecycle)
    lifecycle.execution = Mock()
    lifecycle.execution.list_positions.return_value = [
        {"symbol": "US.XOM", "quantity": 10, "average_price": 100.0}
    ]
    lifecycle.positions = Mock()
    lifecycle.positions.get.return_value = None
    lifecycle._state = Mock()
    lifecycle._state.get.return_value = None
    lifecycle.telegram = None
    lifecycle.close_position = Mock()
    lifecycle._notify_text = Mock()

    assert lifecycle.force_flat_and_verify(max_attempts=1, retry_delay_seconds=0) is False
    lifecycle.close_position.assert_not_called()
    assert "saved state missing" in capsys.readouterr().out
    lifecycle._notify_text.assert_called_once()


def test_force_flat_restores_active_persisted_state_before_close():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from ai_henge_fund.portfolio.manager import PositionManager

    lifecycle = MoomooPaperTradeLifecycle.__new__(MoomooPaperTradeLifecycle)
    lifecycle.execution = Mock()
    lifecycle.execution.list_positions.side_effect = [
        [{"symbol": "US.TSLA", "quantity": 7, "average_price": 250.0}],
        [],
    ]
    lifecycle.positions = PositionManager()
    lifecycle._state = Mock()
    lifecycle._state.get.return_value = SimpleNamespace(
        symbol="US.TSLA",
        side="SELL",
        quantity=7.0,
        entry_price=248.0,
        stop_price=255.0,
        target_price=235.0,
        broker_order_id="entry-tsla",
        status="OPEN",
    )
    lifecycle.telegram = None
    lifecycle._notify_text = Mock()
    lifecycle._quote = Mock()
    lifecycle._quote.get_market_snapshot.return_value = (
        0,
        SimpleNamespace(empty=False, iloc=[{"last_price": 250.0}]),
    )

    def assert_restored_before_close(**kwargs):
        position = lifecycle.positions.get("US.TSLA")
        assert position is not None
        assert position.quantity == -7
        assert position.average_price == 250.0
        assert position.stop_price == 255.0
        assert position.target_price == 235.0
        return SimpleNamespace(action="CLOSE")

    lifecycle.close_position = Mock(side_effect=assert_restored_before_close)

    assert lifecycle.force_flat_and_verify(max_attempts=1, retry_delay_seconds=0) is True
    lifecycle.close_position.assert_called_once()
    lifecycle.execution.list_positions.assert_called()



def test_force_flat_reconciles_stale_closed_state_without_overwriting_old_trade(capsys):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from ai_henge_fund.portfolio.manager import PositionManager

    lifecycle = MoomooPaperTradeLifecycle.__new__(MoomooPaperTradeLifecycle)
    lifecycle.execution = Mock()
    lifecycle.execution.list_positions.side_effect = [
        [{"symbol": "US.AMD", "quantity": -12, "average_price": 140.0}],
        [],
    ]
    lifecycle.positions = PositionManager()
    lifecycle._state = Mock()
    lifecycle._state.get.return_value = SimpleNamespace(
        symbol="US.AMD", side="BUY", quantity=12.0, entry_price=135.0,
        stop_price=130.0, target_price=150.0, broker_order_id="old-entry",
        status="CLOSED",
    )
    lifecycle.telegram = None
    lifecycle._notify_text = Mock()
    lifecycle._quote = Mock()
    lifecycle._quote.get_market_snapshot.return_value = (
        0, SimpleNamespace(empty=False, iloc=[{"last_price": 140.0}])
    )

    def close_after_reconcile(**kwargs):
        position = lifecycle.positions.get("US.AMD")
        assert position is not None
        assert position.quantity == -12
        assert position.average_price == 140.0
        assert position.stop_price is None
        assert position.target_price is None
        return SimpleNamespace(action="CLOSE")

    lifecycle.close_position = Mock(side_effect=close_after_reconcile)

    assert lifecycle.force_flat_and_verify(max_attempts=1, retry_delay_seconds=0) is True
    lifecycle._state.upsert.assert_called_once()
    saved = lifecycle._state.upsert.call_args.kwargs
    assert saved["side"] == "SELL"
    assert saved["quantity"] == 12
    assert saved["broker_order_id"].startswith("reconciled-US.AMD-")
    lifecycle._state.record_open.assert_called_once()
    assert lifecycle._state.record_open.call_args.kwargs["trade_id"] == (
        "moomoo-" + saved["broker_order_id"]
    )
    lifecycle.close_position.assert_called_once()
    assert "isolated journal entry created" in capsys.readouterr().out
