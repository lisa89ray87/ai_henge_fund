from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event, Thread
from time import sleep

from moomoo import OpenQuoteContext

from ai_henge_fund.alerts.telegram import TelegramNotifier
from ai_henge_fund.execution.moomoo_order_monitor import FILLED_ALL, MoomooPaperOrderMonitor
from ai_henge_fund.execution.moomoo_paper import MoomooPaperExecution
from ai_henge_fund.paper_trading.engine import PaperTrade
from ai_henge_fund.paper_trading.trade_journal import TradeJournal
from ai_henge_fund.portfolio.manager import PositionManager
from ai_henge_fund.portfolio.persistent_trade_state import PersistentTradeStateStore


@dataclass(frozen=True)
class MoomooLifecycleResult:
    action: str
    trade: PaperTrade | None
    reason: str
    broker_order_id: str | None = None
    broker_status: str | None = None
    entry_price: float | None = None
    stop_price: float | None = None
    target_price: float | None = None


class MoomooPaperTradeLifecycle:
    """Execute and resume the strategy lifecycle through Moomoo US SIMULATE only."""

    def __init__(self, execution, monitor, positions, telegram=None, *, fill_timeout_seconds=30, exit_poll_seconds=2.0):
        self.execution = execution
        self.monitor = monitor
        self.positions = positions
        self.telegram = telegram
        self.fill_timeout_seconds = fill_timeout_seconds
        self.exit_poll_seconds = exit_poll_seconds
        self._watchers: dict[str, tuple[Event, Thread]] = {}
        self._target_orders: dict[str, str] = {}
        self._quote = OpenQuoteContext(host="127.0.0.1", port=11111)
        self._state = PersistentTradeStateStore()
        self._trade_journal = TradeJournal()

    def close(self) -> None:
        for stop_event, _thread in list(self._watchers.values()):
            stop_event.set()
        self._watchers.clear()
        self._quote.close()
        self.execution.close()
        self.monitor.close()

    def reconcile_startup(self) -> int:
        """Rebuild in-memory positions and restore target orders and stop watchers."""
        broker_positions = self.execution.list_positions()
        broker_by_symbol = {row["symbol"]: row for row in broker_positions}
        working_orders = self.execution.list_open_orders()
        open_states = {state.symbol: state for state in self._state.open_states()}

        for row in broker_positions:
            symbol = row["symbol"]
            state = open_states.get(symbol)
            if state is None:
                self.positions.restore(symbol, row["quantity"], row["average_price"])
                print(f"RECONCILE {symbol}: broker position found without saved trade state")
                self._notify_text(
                    f"⚠️ POSITION RECONCILIATION\n{symbol}: existing Moomoo paper position found, "
                    "but AI Henge Fund has no saved entry/target/stop history. Manual review required."
                )
                continue

            signed_qty = abs(row["quantity"]) if state.side == "BUY" else -abs(row["quantity"])
            self.positions.restore(
                symbol, signed_qty, row["average_price"],
                stop_price=state.stop_price, target_price=state.target_price,
            )
            print(
                f"RECONCILE {symbol}: {state.side} qty={abs(signed_qty):g} "
                f"entry=${row['average_price']:,.4f} target={state.target_price} stop={state.stop_price}"
            )

            target_order_id = self._matching_exit_order_id(working_orders, symbol, state.target_price, state.side)
            if target_order_id:
                self._target_orders[symbol] = target_order_id
                print(f"RECONCILE {symbol}: target order found {target_order_id} @ ${state.target_price:,.4f}")
            elif state.target_price and state.target_price > 0:
                target_order_id = self._arm_target(symbol, state.side, int(abs(signed_qty)), float(state.target_price), notify=True)

            if state.stop_price and not self._has_active_stop_watcher(symbol):
                self._start_exit_watcher(symbol, state.side, int(abs(signed_qty)), state.stop_price, target_order_id)
                print(f"RECONCILE {symbol}: stop watcher restored @ ${state.stop_price:,.4f}")
            elif target_order_id and not self._has_active_stop_watcher(symbol):
                self._start_exit_watcher(symbol, state.side, int(abs(signed_qty)), 0.0, target_order_id)
                print(f"RECONCILE {symbol}: target watcher restored without local stop")

        for symbol in open_states:
            if symbol not in broker_by_symbol:
                self._state.mark_closed(symbol)
                print(f"RECONCILE {symbol}: saved position is no longer present in Moomoo; marked CLOSED")

        count = len(broker_positions)
        self._notify_text(
            f"🔄 SESSION RESUMED\nExisting paper positions: {count}\n"
            f"Saved trade states checked: {len(open_states)}\n"
            "Moomoo is the position source of truth; unmatched positions require manual review."
        )
        return count

    def force_flat_and_verify(self, *, max_attempts: int = 3, retry_delay_seconds: float = 1.0) -> bool:
        """Close locally known paper positions and verify the broker is flat."""
        for attempt in range(1, max(1, max_attempts) + 1):
            broker_positions = self.execution.list_positions()
            if not broker_positions:
                return True
            for row in broker_positions:
                symbol = str(row["symbol"]).strip().upper()
                local = self.positions.get(symbol)
                if local is None:
                    saved_state = self._state.get(symbol)
                    if (
                        saved_state is not None
                        and str(saved_state.status).upper() in {"OPEN", "PARTIAL"}
                        and str(saved_state.side).upper() in {"BUY", "SELL"}
                    ):
                        broker_quantity = abs(float(row.get("quantity", 0) or 0))
                        broker_average_price = float(row.get("average_price", 0) or 0)
                        if broker_quantity <= 0 or broker_average_price <= 0:
                            print(
                                f"FORCE-FLAT {symbol}: persisted state exists but broker "
                                "quantity/average price is invalid; refusing close."
                            )
                            continue
                        signed_quantity = (
                            broker_quantity
                            if str(saved_state.side).upper() == "BUY"
                            else -broker_quantity
                        )
                        local = self.positions.restore(
                            symbol,
                            signed_quantity,
                            broker_average_price,
                            stop_price=saved_state.stop_price,
                            target_price=saved_state.target_price,
                        )
                        print(
                            f"FORCE-FLAT {symbol}: restored active persisted state "
                            f"from Neon using broker quantity={broker_quantity:g} "
                            f"average=${broker_average_price:,.4f}."
                        )
                    elif saved_state is not None and str(saved_state.status).upper() == "CLOSED":
                        # The broker is the source of truth at the force-flat boundary.
                        # A CLOSED current-state row can be stale (for example, after a
                        # prior session close was recorded while the broker retained a
                        # residual position). Keep this exit separate from the old trade.
                        broker_quantity = float(row.get("quantity", 0) or 0)
                        broker_average_price = float(row.get("average_price", 0) or 0)
                        if abs(broker_quantity) <= 0 or broker_average_price <= 0:
                            print(
                                f"FORCE-FLAT {symbol}: CLOSED saved state and invalid "
                                "broker quantity/average price; refusing close."
                            )
                            continue
                        side = "BUY" if broker_quantity > 0 else "SELL"
                        quantity = abs(broker_quantity)
                        reconciled_at = datetime.now(timezone.utc)
                        reconciliation_id = (
                            f"reconciled-{symbol}-{int(reconciled_at.timestamp() * 1000)}"
                        )
                        trade_id = f"moomoo-{reconciliation_id}"
                        self._state.upsert(
                            symbol=symbol, side=side, quantity=quantity,
                            entry_price=broker_average_price, stop_price=None,
                            target_price=None, broker_order_id=reconciliation_id,
                            status="OPEN",
                        )
                        self._state.record_open(
                            trade_id=trade_id, symbol=symbol, side=side,
                            quantity=quantity, entry_price=broker_average_price,
                            stop_price=None, target_price=None,
                            broker_entry_order_id=reconciliation_id,
                            opened_at=reconciled_at,
                        )
                        local = self.positions.restore(
                            symbol, broker_quantity, broker_average_price,
                            stop_price=None, target_price=None,
                        )
                        self._notify_text(
                            f"⚠️ FORCE-FLAT RECONCILIATION\\n{symbol}: broker position "
                            f"{side} {quantity:g} restored from Moomoo; a separate "
                            "reconciliation journal entry was created before closing."
                        )
                        print(
                            f"FORCE-FLAT {symbol}: restored broker position from stale "
                            f"CLOSED state ({side} {quantity:g} @ ${broker_average_price:,.4f}); "
                            "isolated journal entry created."
                        )
                    else:
                        state_status = (
                            f"saved state status={saved_state.status}"
                            if saved_state is not None
                            else "saved state missing"
                        )
                        print(
                            f"FORCE-FLAT {symbol}: broker position has no active local state "
                            f"({state_status}); refusing blind close. "
                            "Manual broker-side reconciliation is required."
                        )
                        continue
                try:
                    quote_ret, quote_data = self._quote.get_market_snapshot([symbol])
                    if quote_ret != 0 or quote_data is None or quote_data.empty:
                        print(f"FORCE-FLAT {symbol}: quote unavailable on attempt {attempt}")
                        continue
                    price = float(quote_data.iloc[0].get("last_price", 0.0) or 0.0)
                    if price <= 0:
                        print(f"FORCE-FLAT {symbol}: invalid quote on attempt {attempt}")
                        continue
                    result = self.close_position(symbol=symbol, price=price, market=True)
                    print(f"FORCE-FLAT {symbol}: attempt={attempt} action={result.action} price=${price:,.4f}")
                except Exception as exc:
                    print(f"FORCE-FLAT {symbol}: attempt={attempt} FAILED ({exc})")
            if attempt < max(1, max_attempts):
                sleep(max(0.0, retry_delay_seconds))
        remaining = self.execution.list_positions()
        if remaining:
            symbols = ", ".join(str(row["symbol"]) for row in remaining)
            self._notify_text("🚨 FORCE-FLAT FAILED\n" + f"Moomoo paper broker still reports open position(s): {symbols}. Overnight handoff is blocked; manual intervention is required.")
            print(f"FORCE-FLAT FAILED: broker still has {symbols}")
            return False
        return True
    def overnight_handoff(self) -> bool:
        """Stop agent-side monitoring only after broker-flat verification."""
        broker_positions = self.execution.list_positions()
        if broker_positions:
            symbols = ", ".join(str(row["symbol"]) for row in broker_positions)
            print(f"OVERNIGHT HANDOFF BLOCKED: broker still has {symbols}")
            self._notify_text("🚨 OVERNIGHT HANDOFF BLOCKED\n" + f"Moomoo paper broker still reports open position(s): {symbols}. The agent will not silently stop monitoring an open position.")
            return False
        for position in self.positions.all():
            target_order_id = self._target_orders.pop(position.symbol, None)
            if target_order_id:
                try:
                    self.execution.cancel(target_order_id)
                except Exception as exc:
                    print(f"HANDOFF {position.symbol}: target cancellation failed: {exc}")
            self._stop_watcher(position.symbol)
            side = "LONG" if position.quantity > 0 else "SHORT"
            target = f"${position.target_price:,.4f}" if position.target_price is not None else "N/A"
            stop = f"${position.stop_price:,.4f}" if position.stop_price is not None else "N/A"
            self._notify_text(
                f"🌙 OVERNIGHT HANDOFF — {position.symbol} {side}\n"
                f"Entry: ${position.average_price:,.4f}\n"
                f"Target: {target}\n"
                f"Stop: {stop}\n"
                "AI Henge Fund will NOT monitor pre-market, after-hours, or overnight. "
                "Please monitor the position and create any extended-hours protection manually."
            )
        return True

    def open(self, *, symbol, side, quantity, price, stop_price=None, target_price=None):
        side = side.upper()
        symbol = symbol.strip().upper()
        if side not in {"BUY", "SELL"}:
            return MoomooLifecycleResult("WAIT", None, "Unsupported opening side")
        if quantity <= 0 or price <= 0:
            return MoomooLifecycleResult("WAIT", None, "Invalid quantity or price")
        if self.positions.get(symbol) is not None:
            return MoomooLifecycleResult("WAIT", None, "Position already open")

        requested_quantity = int(quantity)
        if float(requested_quantity) != float(quantity):
            return MoomooLifecycleResult("WAIT", None, "Moomoo stock paper execution requires whole-share quantity")

        order = self.execution.place_limit(symbol=symbol, side=side, quantity=requested_quantity, price=price)
        status = self.monitor.wait_for_terminal(order.order_id, timeout_seconds=self.fill_timeout_seconds)
        if status.status != FILLED_ALL or status.filled_quantity < requested_quantity:
            # Never leave a timed-out entry silently working. Cancel the remainder,
            # then re-read the broker order so a late/partial fill is reconciled.
            try:
                self.execution.cancel(order.order_id)
            except Exception as exc:
                print(f"OPEN {symbol}: pending entry cancellation failed: {exc}")
            try:
                status = self.monitor.get(order.order_id)
            except Exception as exc:
                print(f"OPEN {symbol}: final pending-entry reconciliation failed: {exc}")
                return MoomooLifecycleResult(
                    "PENDING", None, "Moomoo paper entry requires broker reconciliation",
                    broker_order_id=order.order_id, broker_status=status.status,
                    entry_price=price, stop_price=stop_price, target_price=target_price,
                )
            if status.filled_quantity <= 0:
                return MoomooLifecycleResult(
                    "PENDING", None, "Moomoo paper entry cancelled/unfilled",
                    broker_order_id=order.order_id, broker_status=status.status,
                    entry_price=price, stop_price=stop_price, target_price=target_price,
                )
            print(f"OPEN {symbol}: reconciled partial/late fill qty={status.filled_quantity:g} status={status.status}")

        fill_quantity = min(float(status.filled_quantity), float(requested_quantity))
        fill_price = status.average_price or price
        signed_quantity = fill_quantity if side == "BUY" else -fill_quantity
        trade = PaperTrade(
            trade_id=f"moomoo-{order.order_id}", symbol=symbol, side=side,
            quantity=fill_quantity, price=fill_price,
            executed_at=datetime.now(timezone.utc), status=FILLED_ALL,
            metadata={
                "broker": "moomoo", "trading_environment": "SIMULATE",
                "broker_order_id": order.order_id, "broker_status": status.status,
                "entry_price": fill_price, "stop_price": stop_price, "target_price": target_price,
                "position_size_source": "ai",
            },
        )
        self.positions.open_signed(symbol, signed_quantity, fill_price, stop_price=stop_price, target_price=target_price)
        self._state.upsert(
            symbol=symbol, side=side, quantity=fill_quantity, entry_price=fill_price,
            stop_price=stop_price, target_price=target_price, broker_order_id=order.order_id,
        )
        self._state.record_open(
            trade_id=trade.trade_id, symbol=symbol, side=side, quantity=fill_quantity,
            entry_price=fill_price, stop_price=stop_price, target_price=target_price,
            broker_entry_order_id=order.order_id, opened_at=trade.executed_at,
        )
        self._notify(trade, "MOOMOO_PAPER_FILL", stop_price=stop_price, target_price=target_price)

        target_order_id = None
        target_protection_ok = True
        if target_price is not None and target_price > 0:
            target_order_id = self._arm_target(symbol, side, int(fill_quantity), float(target_price), notify=True)
            target_protection_ok = target_order_id is not None

        if (stop_price is not None and stop_price > 0) or target_order_id:
            self._start_exit_watcher(
                symbol,
                side,
                int(fill_quantity),
                float(stop_price or 0.0),
                target_order_id,
            )
            if stop_price is not None and stop_price > 0:
                print(f"  paper stop watcher: ${float(stop_price):,.4f}")
            elif target_order_id:
                print("  paper target watcher: active (no local stop configured)")

        reason = "Moomoo paper order fully filled; exit protection armed" if target_protection_ok else "Moomoo paper entry filled; STOP watcher armed but TARGET order verification failed"
        return MoomooLifecycleResult(
            "OPEN", trade, reason,
            broker_order_id=order.order_id, broker_status=status.status,
            entry_price=fill_price, stop_price=stop_price, target_price=target_price,
        )

    def close_position(self, *, symbol, price, market: bool = False, reason: str = "CLOSE"):
        symbol = symbol.strip().upper()
        position = self.positions.get(symbol)
        if position is None:
            return MoomooLifecycleResult("WAIT", None, "No open position")
        self._stop_watcher(symbol)
        target_order_id = self._target_orders.pop(symbol, None)
        if target_order_id:
            try:
                self.execution.cancel(target_order_id)
            except Exception as exc:
                print(f"CLOSE {symbol}: target cancellation failed: {exc}")
        closing_side = "SELL" if position.quantity > 0 else "BUY"
        quantity = abs(position.quantity)
        if float(int(quantity)) != float(quantity):
            return MoomooLifecycleResult("WAIT", None, "Moomoo stock paper execution requires whole-share quantity")
        order = (self.execution.place_market(symbol=symbol, side=closing_side, quantity=int(quantity)) if market else self.execution.place_limit(symbol=symbol, side=closing_side, quantity=int(quantity), price=price))
        status = self.monitor.wait_for_terminal(order.order_id, timeout_seconds=self.fill_timeout_seconds)
        if status.status != FILLED_ALL or status.filled_quantity <= 0:
            # Reconcile the close before declaring it pending. If nothing filled,
            # restore the position's target/stop protection instead of leaving it naked.
            try:
                self.execution.cancel(order.order_id)
            except Exception as exc:
                print(f"CLOSE {symbol}: pending close cancellation failed: {exc}")
            try:
                status = self.monitor.get(order.order_id)
            except Exception as exc:
                print(f"CLOSE {symbol}: final close reconciliation failed: {exc}")
                restored_target = self._restore_target_after_partial(symbol, position)
                self._start_exit_watcher(
                    symbol, "BUY" if position.quantity > 0 else "SELL",
                    int(abs(position.quantity)), position.stop_price or 0, restored_target,
                )
                return MoomooLifecycleResult("PENDING", None, "Moomoo paper close requires broker reconciliation", broker_order_id=order.order_id, broker_status=status.status)
            if status.filled_quantity <= 0:
                restored_target = self._restore_target_after_partial(symbol, position)
                self._start_exit_watcher(
                    symbol, "BUY" if position.quantity > 0 else "SELL",
                    int(abs(position.quantity)), position.stop_price or 0, restored_target,
                )
                return MoomooLifecycleResult("PENDING", None, "Moomoo paper close cancelled/unfilled; exit protection restored", broker_order_id=order.order_id, broker_status=status.status)
            print(f"CLOSE {symbol}: reconciled partial/late fill qty={status.filled_quantity:g} status={status.status}")
        fill_price = status.average_price or price
        trade = PaperTrade(
            trade_id=f"moomoo-{order.order_id}", symbol=symbol, side=closing_side,
            quantity=status.filled_quantity, price=fill_price, executed_at=datetime.now(timezone.utc), status=FILLED_ALL,
            metadata={"broker": "moomoo", "trading_environment": "SIMULATE", "broker_order_id": order.order_id, "broker_status": status.status},
        )
        filled = min(float(status.filled_quantity), quantity)
        self._record_exit(symbol, trade, fill_price, order.order_id, reason)
        remaining = self._reduce_after_exit(symbol, filled)
        if remaining is None:
            self._target_orders.pop(symbol, None)
            self._state.mark_closed(symbol)
            self._notify(trade, "MOOMOO_PAPER_THESIS_REVERSAL_FILL" if reason == "THESIS_REVERSAL" else "MOOMOO_PAPER_CLOSE_FILL")
            return MoomooLifecycleResult("CLOSE", trade, "Moomoo paper close order fully filled", broker_order_id=order.order_id, broker_status=status.status)

        new_target = self._restore_target_after_partial(symbol, remaining)
        self._start_exit_watcher(symbol, "BUY" if remaining.quantity > 0 else "SELL", int(abs(remaining.quantity)), remaining.stop_price or 0, new_target)
        self._notify(trade, "MOOMOO_PAPER_PARTIAL_CLOSE_FILL", stop_price=remaining.stop_price, target_price=remaining.target_price)
        return MoomooLifecycleResult("PARTIAL_CLOSE", trade, "Moomoo paper close partially filled; remaining position preserved", broker_order_id=order.order_id, broker_status=status.status)

    def _start_exit_watcher(self, symbol, entry_side, quantity, stop_price, target_order_id):
        self._stop_watcher(symbol)
        if (not stop_price or stop_price <= 0) and not target_order_id:
            return
        stop_event = Event()
        thread = Thread(target=self._watch_exit, args=(symbol, entry_side, quantity, stop_price, target_order_id, stop_event), daemon=True)
        self._watchers[symbol] = (stop_event, thread)
        thread.start()

    def _has_active_stop_watcher(self, symbol):
        watcher = self._watchers.get(symbol)
        return watcher is not None and watcher[1].is_alive() and not watcher[0].is_set()

    def _stop_watcher(self, symbol):
        watcher = self._watchers.pop(symbol, None)
        if watcher is not None:
            watcher[0].set()

    def _watch_exit(self, symbol, entry_side, quantity, stop_price, target_order_id, stop_event):
        target_filled_seen = 0.0
        while not stop_event.is_set():
            try:
                position = self.positions.get(symbol)
                if position is None:
                    return
                current_quantity = abs(position.quantity)
                if target_order_id:
                    target_status = self.monitor.get(target_order_id)
                    broker_filled = max(0.0, float(target_status.filled_quantity or 0.0))
                    delta = broker_filled - target_filled_seen
                    if delta > 0:
                        delta = min(delta, current_quantity)
                        fill_price = target_status.average_price or stop_price
                        trade = self._exit_trade(symbol, "SELL" if entry_side == "BUY" else "BUY", delta, fill_price, target_order_id, "TARGET")
                        target_filled_seen += delta
                        remaining = self.positions.get(symbol)
                        if remaining is None:
                            self._notify(trade, "MOOMOO_PAPER_TARGET_FILL", target_price=fill_price)
                            return
                        self._notify(trade, "MOOMOO_PAPER_TARGET_PARTIAL_FILL", target_price=fill_price)
                        current_quantity = abs(remaining.quantity)

                    if target_status.status in {"CANCELLED_ALL", "FAILED", "DELETED", "DISABLED", "FILL_CANCELLED"}:
                        lost_order_id = target_order_id
                        target_order_id = None
                        self._target_orders.pop(symbol, None)
                        self._notify_text(
                            f"⚠️ TARGET ORDER LOST\n{symbol}: target order {lost_order_id} became inactive. "
                            "Stop watcher remains active."
                        )
                    elif target_status.status == FILLED_ALL and self.positions.get(symbol) is not None:
                        remaining = self.positions.get(symbol)
                        target_order_id = self._arm_target(symbol, entry_side, int(abs(remaining.quantity)), float(remaining.target_price), notify=True) if remaining and remaining.target_price else None
                        target_filled_seen = 0.0

                if stop_price and stop_price > 0:
                    ret, data = self._quote.get_market_snapshot([symbol])
                    if ret != 0 or data.empty:
                        sleep(self.exit_poll_seconds)
                        continue
                    last_price = float(data.iloc[0].get("last_price", 0.0) or 0.0)
                    triggered = last_price <= stop_price if entry_side == "BUY" else last_price >= stop_price
                    if triggered:
                        if target_order_id:
                            try:
                                self.execution.cancel(target_order_id)
                            except Exception as exc:
                                print(f"EXIT {symbol}: target cancellation failed: {exc}")
                        exit_side = "SELL" if entry_side == "BUY" else "BUY"
                        current_position = self.positions.get(symbol)
                        if current_position is None:
                            return
                        exit_quantity = int(abs(current_position.quantity))
                        exit_order = self.execution.place_market(symbol=symbol, side=exit_side, quantity=exit_quantity)
                        exit_status = self.monitor.wait_for_terminal(exit_order.order_id, timeout_seconds=self.fill_timeout_seconds)
                        if exit_status.status == FILLED_ALL and exit_status.filled_quantity > 0:
                            fill_price = exit_status.average_price or last_price
                            trade = self._exit_trade(symbol, exit_side, exit_status.filled_quantity, fill_price, exit_order.order_id, "STOP")
                            self._notify(trade, "MOOMOO_PAPER_STOP_FILL", stop_price=stop_price)
                            return
                        # Do not abandon the stop watcher after a timeout. Cancel any
                        # still-working order, reconcile it, then retry on the next loop.
                        try:
                            self.execution.cancel(exit_order.order_id)
                        except Exception as exc:
                            print(f"EXIT {symbol}: stop-order cancellation failed: {exc}")
                        try:
                            final_status = self.monitor.get(exit_order.order_id)
                        except Exception as exc:
                            print(f"EXIT {symbol}: stop-order reconciliation failed: {exc}")
                            continue
                        if final_status.filled_quantity > 0:
                            fill_price = final_status.average_price or last_price
                            trade = self._exit_trade(symbol, exit_side, final_status.filled_quantity, fill_price, exit_order.order_id, "STOP")
                            self._notify(trade, "MOOMOO_PAPER_STOP_FILL", stop_price=stop_price)
                            return
                        print(f"EXIT {symbol}: stop exit not filled ({final_status.status}); watcher will retry.")
            except Exception as exc:
                print(f"EXIT {symbol}: watcher error: {exc}")
            sleep(self.exit_poll_seconds)

    def _exit_trade(self, symbol, side, quantity, price, order_id, reason):
        trade = PaperTrade(
            trade_id=f"moomoo-{order_id}", symbol=symbol, side=side, quantity=quantity, price=price,
            executed_at=datetime.now(timezone.utc), status=FILLED_ALL,
            metadata={"broker": "moomoo", "trading_environment": "SIMULATE", "broker_order_id": order_id},
        )
        self._record_exit(symbol, trade, price, order_id, reason)
        remaining = self._reduce_after_exit(symbol, float(quantity))
        self._target_orders.pop(symbol, None) if remaining is None else None
        if remaining is None:
            self._state.mark_closed(symbol)
        return trade

    def _reduce_after_exit(self, symbol, quantity):
        remaining = self.positions.reduce(symbol, quantity)
        if remaining is None:
            return None
        try:
            self._state.update_remaining_quantity(symbol=symbol, quantity=abs(remaining.quantity), status="OPEN")
        except Exception as exc:
            print(f"STATE {symbol}: partial quantity update failed: {exc}")
        return remaining

    def _restore_target_after_partial(self, symbol, position):
        if position.target_price is None or position.target_price <= 0:
            return None
        return self._arm_target(symbol, "SELL" if position.quantity > 0 else "BUY", int(abs(position.quantity)), float(position.target_price), notify=True)

    def _arm_target(self, symbol, entry_side, quantity, target_price, *, notify):
        if not target_price or target_price <= 0 or quantity <= 0:
            return None
        target_side = "SELL" if entry_side == "BUY" else "BUY"
        try:
            target_order = self.execution.place_limit(symbol=symbol, side=target_side, quantity=int(quantity), price=float(target_price))
            self._target_orders[symbol] = target_order.order_id
            print(f"  paper target order VERIFIED: {target_order.order_id} @ ${float(target_price):,.4f} status={target_order.status}")
            if notify:
                self._notify_text(
                    f"🎯 TARGET ORDER ARMED\n{symbol} {target_side} {int(quantity)} @ ${float(target_price):,.4f}\n"
                    f"Target order ID: {target_order.order_id}\nStatus: {target_order.status}"
                )
            return target_order.order_id
        except Exception as exc:
            print(f"  paper target order FAILED VERIFICATION: {exc}")
            self._notify_exit_protection_failed(symbol, target_side, int(quantity), float(target_price), str(exc))
            return None

    def _record_exit(self, symbol, trade, price, order_id, reason):
        state = self._state.get(symbol)
        if state is None:
            self._notify_text(
                f"⚠️ TRADE JOURNAL MISSING\n{symbol}: exit {trade.trade_id} cannot be linked to saved entry state. "
                "Manual review required."
            )
            return
        trade_id = f"moomoo-{state.broker_order_id}"
        self._trade_journal.record_exit(
            trade_id=trade_id,
            entry_side=state.side,
            entry_price=float(state.entry_price),
            quantity=float(trade.quantity),
            exit_price=float(price),
            reason=reason,
            broker_exit_order_id=order_id,
            exited_at=trade.executed_at,
        )
        self._state.record_exit(
            trade_id=trade_id, quantity=trade.quantity, exit_price=price,
            exit_reason=reason, broker_exit_order_id=order_id, closed_at=trade.executed_at,
        )

    @staticmethod
    def _matching_exit_order_id(orders, symbol, target_price, entry_side) -> str | None:
        if target_price is None:
            return None
        exit_side = "SELL" if entry_side == "BUY" else "BUY"
        for row in orders:
            if row["symbol"] == symbol and row["side"].endswith(exit_side) and abs(row["price"] - target_price) < 1e-6:
                return row["order_id"]
        return None

    def _notify(self, trade, event, *, stop_price=None, target_price=None):
        if self.telegram is not None:
            self.telegram.send_trade_event(
                symbol=trade.symbol, side=trade.side, quantity=trade.quantity, price=trade.price,
                event=event, order_id=trade.trade_id, stop_price=stop_price, target_price=target_price,
            )

    def _notify_text(self, message):
        if self.telegram is not None:
            try:
                self.telegram.send_text(message)
            except Exception as exc:
                print(f"TELEGRAM: notification failed: {exc}")

    def _notify_exit_protection_failed(self, symbol, side, quantity, target_price, error):
        self._notify_text(
            f"⚠️ EXIT PROTECTION FAILED\n{symbol} {side} {quantity} @ ${target_price:,.4f}\n"
            f"Error: {error}\nSTOP watcher remains the only active protection."
        )
