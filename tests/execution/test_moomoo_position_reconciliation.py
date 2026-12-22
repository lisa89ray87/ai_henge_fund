from __future__ import annotations

from math import nan

from ai_henge_fund.execution.moomoo_paper import MoomooPaperExecution


class FakeRow(dict):
    def to_dict(self):
        return dict(self)


class FakeFrame:
    empty = False

    def __init__(self, rows):
        self.rows = rows

    def iterrows(self):
        return enumerate(self.rows)


class FakeTradeContext:
    def __init__(self, rows):
        self.rows = rows

    def position_list_query(self, *, trd_env):
        return 0, FakeFrame([FakeRow(row) for row in self.rows])


def test_list_positions_ignores_zero_and_non_finite_quantities():
    adapter = MoomooPaperExecution.__new__(MoomooPaperExecution)
    adapter._ctx = FakeTradeContext([
        {"code": "US.DELL", "qty": 0.0, "cost_price": 350.84},
        {"code": "US.MU", "qty": nan, "cost_price": 779.80},
        {"code": "US.JPM", "qty": float("inf"), "cost_price": 307.88},
        {"code": "US.AAPL", "qty": 3.0, "cost_price": 200.0},
    ])

    positions = adapter.list_positions()

    assert [row["symbol"] for row in positions] == ["US.AAPL"]
    assert positions[0]["quantity"] == 3.0
    assert positions[0]["average_price"] == 200.0


def test_list_positions_keeps_negative_short_quantity():
    adapter = MoomooPaperExecution.__new__(MoomooPaperExecution)
    adapter._ctx = FakeTradeContext([
        {"code": "US.TSLA", "qty": -2.0, "cost_price": 250.0},
    ])

    positions = adapter.list_positions()

    assert len(positions) == 1
    assert positions[0]["symbol"] == "US.TSLA"
    assert positions[0]["quantity"] == -2.0
