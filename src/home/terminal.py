"""Durable terminal ledger. Only a complete backpack scan can change stock or credit a request."""

import json
import math
import os
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QLockFile

from src.core.user_data import HOME_TERMINAL_FILE
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import (
    BACKPACK_ITEMS,
    FOOD_PRIORITIES,
    PARTICLE_IDS,
    TERMINAL_RECIPES,
    output_ids,
    stock_count,
)
from src.home.planner import (
    PARTICLES,
    Order,
    Plan,
    max_equipment_quantity,
    max_item_quantity,
    plan_equipment,
    plan_items,
)

MAX_QUANTITY = 99999
MIN_EQUIP_QUANTITY = 1
MAX_EQUIP_QUANTITY = 999
MIN_EQUIP_TARGET = MIN_EQUIP_QUANTITY
MAX_EQUIP_TARGET = MAX_EQUIP_QUANTITY


@dataclass(slots=True)
class Rule:
    threshold: int
    quantity: int
    enabled: bool = True
    kiln: bool = False


@dataclass(slots=True)
class Request:
    item: int
    quantity: int
    source: str
    done: int = 0
    kiln: bool = False

    owner: str = ""
    # Exact products can only spend stock above this request's starting quantity.
    baseline: int | None = None
    # Requests placed while inventory needs a refresh lock their baseline on the next full scan.
    awaiting_baseline: bool = False

    @property
    def remaining(self):
        return self.quantity - self.done


@dataclass(slots=True)
class EquipRequest:
    item: int
    quantity: int
    done: int = 0
    baseline: int | None = None
    current: int = 0
    checked: bool = False
    started: int = 0
    in_flight: int = 0
    recipe: str = ""
    status: str = ""

    @property
    def remaining(self) -> int:
        return max(0, self.quantity - self.done)

    @property
    def needs_review(self) -> bool:
        return self.status == "批次待核对"


@dataclass(slots=True)
class Slot:
    building: str
    index: int
    item: int
    quantity: int
    started: float
    baseline: float
    observed: int = 0
    id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(slots=True)
class TerminalState:
    updated: float = 0
    stale: bool = False
    stock: Counter[int] = field(default_factory=Counter)
    delta: Counter[int] = field(default_factory=Counter)
    # Keep the latest scan visible even between partial collections.
    wave_stock: Counter[int] | None = None
    # Per physical stack, initial stock plus units already spent on closed requests.
    request_base: Counter[int] = field(default_factory=Counter)
    rules: dict[int, Rule] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)
    running: Counter[int] = field(default_factory=Counter)
    # Per product, the building types used and how many matching cards were visible at start.
    running_buildings: dict[int, dict[str, int]] = field(default_factory=dict)
    uncertain: Counter[int] = field(default_factory=Counter)
    delivery: Counter[int] = field(default_factory=Counter)

    slots: list[Slot] = field(default_factory=list)
    next_check: float = 0
    issued: list[int] = field(default_factory=list)
    account: str = ""
    saved_rules: dict[str, dict[int, Rule]] = field(default_factory=dict)
    deliver_after: int = 0
    delivery_orders: list[Order] = field(default_factory=list)
    # None means no further board production is armed, even if stock is still reserved.
    delivery_kiln: bool | None = None
    equip_stock: dict[int, int] = field(default_factory=dict)
    equip_requests: list[EquipRequest] = field(default_factory=list)

    @property
    def has_item_work(self):
        """Restock suppression lasts through ordinary production, including blocked requests."""
        return bool(self.pending or self.running or self.slots or self.uncertain)

    @property
    def unsettled(self):
        return bool(
            self.has_item_work or self.delivery or self.delivery_orders or self.deliver_after or self.equip_requests
        )

    def bind_empty(self, account):
        """Only a pristine ledger may acquire an owner without confirmation."""
        if self != TerminalState() or not account:
            raise ValueError("Home ledger already in use")
        self.account = account

    def rebind(self, account):
        if account == self.account:
            return
        if self.unsettled:
            raise ValueError("Unsettled home requests")
        if self.rules:
            self.saved_rules[self.account] = self.rules
        self.rules = self.saved_rules.pop(account, {})
        self.account = account
        self.updated = 0
        self.stale = True
        self.stock.clear()
        self.delta.clear()
        self.wave_stock = None
        self.request_base.clear()
        self.running_buildings.clear()
        self.delivery_kiln = None
        self.requests.clear()
        self.equip_stock.clear()
        self.equip_requests.clear()
        self.issued.clear()
        self.next_check = 0

    def queue_order(self, member, item, quantity, *, kiln=False):
        if any(r.owner == member for r in self.pending):
            return False
        self.request(item, quantity, "queue", kiln=kiln)
        self.requests[-1].owner = member
        return True

    @property
    def pending(self):
        return [r for r in self.requests if r.remaining]

    @property
    def needs_refresh(self):
        legacy_batch = self.running and not self.slots and self.wave_stock is None
        return not self.updated or self.stale or bool(self.uncertain or legacy_batch)

    def request(self, item, quantity, source="manual", *, kiln=False):
        if (
            item not in TERMINAL_RECIPES
            or (source == "board" and item in FOOD_PRIORITIES)
            or type(quantity) is not int
            or quantity <= 0
        ):
            raise ValueError("Invalid crafting request")
        awaiting = (not self.updated or self.stale or bool(self.uncertain)) and source != "board"
        baseline = None if (awaiting or item in FOOD_PRIORITIES) else self.stock[item]
        self.requests.append(Request(item, quantity, source, kiln=kiln, baseline=baseline, awaiting_baseline=awaiting))

    def request_equipment(self, item: int, quantity: int) -> None:
        if (
            type(item) is not int
            or item not in EQUIPMENT_TARGETS_BY_ID
            or type(quantity) is not int
            or not (MIN_EQUIP_QUANTITY <= quantity <= MAX_EQUIP_QUANTITY)
        ):
            raise ValueError("Invalid equipment request")
        known = self.equip_stock.get(item)
        for req in self.equip_requests:
            if req.item == item:
                if req.needs_review:
                    raise ValueError("Unconfirmed forge batch")
                req.quantity = quantity
                if req.done >= quantity:
                    req.done = 0
                    req.baseline = None
                req.status = ""
                req.in_flight = 0
                if known is not None:
                    req.current = known
                    req.checked = True
                return
        self.equip_requests.append(
            EquipRequest(
                item=item,
                quantity=quantity,
                baseline=None,
                current=known if known is not None else 0,
                checked=known is not None,
            )
        )

    def remove_equipment_request(self, item: int) -> None:
        self.equip_requests = [r for r in self.equip_requests if r.item != item]

    def reserve_start(self, item: int, count: int) -> None:
        """Freeze the physical inventory before the first click of a wave."""
        if self.wave_stock is None:
            self.wave_stock = self.stock.copy()
        # Inventory can fall between placing a request and actually starting it.
        # Preserve partial progress but never charge a new start for an earlier loss.
        if item in FOOD_PRIORITIES:
            ids = output_ids(item)
            available = Counter({key: self.stock[key] for key in ids})
            for req in self.requests:
                if req.item in ids:
                    available[req.item] -= req.done
            if available.total() < sum(self.request_base.get(key, available[key]) for key in ids):
                for key in ids:
                    self.request_base[key] = available[key]
        else:
            # Rebasing one grade must not turn an earlier grade exchange into a net gain.
            for req in self.requests:
                if req.item == item and req.baseline is not None:
                    req.baseline = min(req.baseline, self.stock[item])
            if item in self.request_base and not any(
                r.item in FOOD_PRIORITIES and item in output_ids(r.item) for r in self.requests
            ):
                self.request_base[item] = min(self.request_base[item], self.stock[item])
        self.uncertain[item] += count

    def _scan_baseline(self) -> Counter[int]:
        """Recover a displaced board baseline only when the reservations corroborate it."""
        if self.wave_stock is not None:
            return self.wave_stock
        if not self.running or self.slots or self.next_check or self.uncertain or not self.deliver_after:
            return self.stock
        # Older revisits saved the new stock and dropped the slots even when
        # a gain was rejected. An uncredited card must identify the pre-scan
        # stock independently. Already settled cards have no pending request.
        requested = Counter()
        for request in self.pending:
            if request.source != "board" or request.done:
                return self.stock
            requested[request.item] += request.quantity
        if not any(self.delta[k] > 0 for k in requested):
            return self.stock
        before = self.stock.copy()
        before.subtract(self.delta)
        if any(n < 0 for n in before.values()) or any(self.delivery[k] - before[k] != n for k, n in requested.items()):
            return self.stock
        return +before

    def _credit_requests(self, before: Counter[int], current: Counter[int]) -> None:
        """Recompute open requests from stock, without counting a dip and recovery twice."""
        base = before.copy()
        for key, count in self.request_base.items():
            base[key] = count
        # Files predating request_base stored only the last quantity and partial credit.
        for req in self.requests:
            ids = output_ids(req.item)
            if req.done and self.request_base.keys().isdisjoint(ids):
                left = req.done
                for key in ids:
                    used = min(left, base[key])
                    base[key] -= used
                    left -= used

        # Allocate exact grades first, then the remaining net gain of the whole recipe.
        # Only closed requests permanently spend units. Partial ones are recalculated
        # against the same starting counts on the next scan, including after a restart.
        available = current.copy()
        available.subtract(base)
        # Keep older flexible receipts below a newly added exact request's boundary.
        # Consecutive exact requests must also exclude one another's receipts after a restart.
        allocated = Counter()
        open_exact_done: Counter[int] = Counter()
        open_exact_keys: set[int] = set()
        for req in self.requests:
            key = req.item
            if key in FOOD_PRIORITIES or req.awaiting_baseline:
                continue
            # Legacy rows have only their last observed quantity and partial progress.
            start = max(before[key] - req.done, base[key]) if req.baseline is None else req.baseline
            req.baseline = max(start, allocated[key])
            req.done = min(req.quantity, max(0, current[key] - req.baseline))
            allocated[key] = req.baseline + req.done
            # A new exact receipt can offset a previous loss in this grade. Debit it
            # even when this stack's net change is still negative for an older request.
            available[key] -= req.done
            if not req.remaining:
                base[key] += req.done
            else:
                open_exact_done[key] += req.done
                open_exact_keys.add(key)
        locked_exact_keys: set[int] = set()
        for req in self.requests:
            key = req.item
            if key in FOOD_PRIORITIES or not req.awaiting_baseline:
                continue
            req.awaiting_baseline = False
            req.baseline = max(current[key], allocated[key])
            req.done = 0
            allocated[key] = req.baseline
            locked_exact_keys.add(key)

        open_priority_ids: set[int] = set()
        for req in self.requests:
            if req.item not in FOOD_PRIORITIES or req.awaiting_baseline:
                continue
            req.done = min(req.quantity, max(0, stock_count(available, req.item)))
            left = req.done
            for key in output_ids(req.item):
                used = min(left, max(0, available[key]))
                available[key] -= used
                if not req.remaining:
                    base[key] += used
                left -= used
            if req.remaining:
                open_priority_ids.update(output_ids(req.item))
        for key in locked_exact_keys:
            if key not in open_priority_ids:
                if key in open_exact_keys:
                    base[key] = max(base[key], current[key] - open_exact_done[key])
                else:
                    base[key] = current[key]
        for req in self.requests:
            if req.item not in FOOD_PRIORITIES or not req.awaiting_baseline:
                continue
            req.awaiting_baseline = False
            req.done = 0
            ids = output_ids(req.item)
            if open_priority_ids.isdisjoint(ids):
                for key in ids:
                    base[key] = current[key] - open_exact_done[key]
        self.requests = self.pending
        self.request_base = Counter({key: base[key] for req in self.requests for key in output_ids(req.item)})

    def _outstanding(self, keys) -> Counter[int]:
        """Which previously started items are still needed by the current requests?"""
        if not keys or not self.requests:
            return Counter()
        # Include intermediates even when their ingredients have already been spent.
        # A finished end product drops its entire dependency chain.
        available = self.stock - self.delivery
        needed = Counter()
        for kiln in {r.kiln for r in self.requests}:
            orders = [Order(r.item, r.remaining) for r in self.requests if r.kiln == kiln]
            plan = plan_items(orders, available, kiln=kiln)
            needed.update(plan.production)
            available -= plan.used
        return Counter({k: needed[k] for k in keys if needed[k]})

    def snapshot(self, counts, *, verified_only=False) -> Counter[int]:
        """Commit every complete scan. Legacy verified_only callers use the same accounting."""
        if any(k not in BACKPACK_ITEMS or type(v) is not int or v < 0 for k, v in counts.items()):
            raise ValueError("Invalid inventory")
        current = Counter(counts)
        before = self._scan_baseline() if self.updated else current
        delta = current.copy()
        delta.subtract(before)
        self.delta = Counter({k: v for k, v in delta.items() if v})
        # A request added after an earlier partial scan cannot spend that scan's gains.
        self._credit_requests(self.stock if self.updated and self.wave_stock is not None else before, current)
        self.stock = current
        self.updated = time.time()
        self.stale = False
        if self.delivery_kiln is not None and (self.deliver_after or not self.delivery_orders):
            self._reconcile_board()
        self.slots.clear()
        self.next_check = 0

        # Retain a duplicate-start guard for unmet demand, never an expected receipt.
        outstanding = self._outstanding(self.running.keys() | self.uncertain.keys())
        self.running = Counter({k: outstanding[k] for k in self.running if outstanding[k]})
        self.running_buildings = {k: v for k, v in self.running_buildings.items() if k in self.running}
        self.uncertain = Counter({k: outstanding[k] for k in self.uncertain if outstanding[k]})
        self.wave_stock = before if self.running or self.uncertain else None
        return self.running.copy()

    def replenish(self, issued: set[int]):
        """Run at most once per item per operation, even across multiple dependency scans."""
        if not self.updated or self.stale:
            return
        busy = {r.item for r in self.pending} | self.running.keys() | self.uncertain.keys()
        for item, rule in self.rules.items():
            if (
                rule.enabled
                and item not in issued
                and item not in busy
                and stock_count(self.stock, item) < rule.threshold
            ):
                self.request(item, rule.quantity, "rule", kiln=rule.kiln)
                issued.add(item)

    def order(self, targets, *, kiln, followup=()):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        if any(key not in BACKPACK_ITEMS for key in targets):
            raise ValueError("Invalid delivery item")
        if self.running or self.uncertain or self.slots:
            raise ValueError("Reconcile active batches before replacing board orders")
        self.delivery = Counter(targets)
        self.delivery_orders = list(followup)
        self.deliver_after = len(self.delivery_orders)
        self.delivery_kiln = kiln if self.delivery else None
        self._reconcile_board(replace=True)

    def _reconcile_board(self, *, replace=False):
        """Board cards require an absolute stock level. Other owners request additional units."""
        requested = Counter()
        for req in self.pending:
            if req.source != "board":
                requested[req.item] += req.remaining
        missing = self.delivery - self.stock - requested

        kept = []
        for req in self.pending:
            if req.source == "board":
                remaining = 0 if replace else missing.pop(req.item, 0)
                if remaining <= 0:
                    # A removed card has already spent its partial credit, even if a
                    # manual request or a flexible grade still shares the same stack.
                    if req.item in self.request_base:
                        self.request_base[req.item] += req.done
                    continue
                req.quantity = req.done + remaining
            kept.append(req)
        self.requests = kept
        retained = {key for req in kept for key in output_ids(req.item)}
        self.request_base = Counter({k: v for k, v in self.request_base.items() if k in retained})
        # Without auto-delivery, reaching the target ends production. A later inventory
        # drop may be a manual submission and must not reactivate the old reservation.
        if not self.deliver_after and self.delivery <= self.stock:
            self.delivery_kiln = None
        if self.delivery_kiln is not None:
            for key, count in missing.items():
                if key in TERMINAL_RECIPES:
                    self.request(key, count, "board", kiln=self.delivery_kiln)

    @property
    def ready_to_deliver(self):
        return bool(
            self.deliver_after
            and not self.stale
            and not self.running
            and not self.uncertain
            and self.delivery <= self.stock
        )

    def confirm_delivery(self, order):
        """Only a counted submission can release one matching card's reservation."""
        self.delivery_orders.remove(order)
        self.deliver_after = 0
        self.delivery_kiln = None
        self.delivery -= Counter({order.item: order.quantity})
        self.stale = True

    def schedule(self, particles=None):
        # Only a planning copy is debited. Keep the scanned amounts intact for the next delta.
        available = self.stock - self.delivery
        available[PARTICLES] = sum(available[pid] for pid in PARTICLE_IDS) if particles is None else particles
        plan = Plan()
        # Plan whole groups when possible so flexible ingredients never take a
        # mandatory stack. A blocked request must not starve independent work.
        # The per-request fallback must give fixed ingredients the same
        # precedence as the combined plan, even if another request is blocked.
        pending = sorted(self.pending, key=lambda r: r.item in FOOD_PRIORITIES)
        groups = [(r.kiln, [Order(r.item, r.remaining)]) for r in pending]
        if pending and len({r.kiln for r in pending}) == 1:
            combined = plan_items([o for _, orders in groups for o in orders], available, kiln=pending[0].kiln)
            if not combined.missing:
                return combined
        for kiln, orders in groups:
            part = plan_items(orders, available, kiln=kiln)
            plan.targets.update(part.targets)
            plan.missing.update(part.missing)
            if part.missing:
                continue
            plan.used.update(part.used)
            plan.jobs.extend(part.jobs)
            available.subtract(part.used)
        return plan

    def _available_stock(
        self,
        *,
        exclude_equip: int | None = None,
        for_equipment: bool = False,
        include_equip: bool = True,
    ) -> Counter[int]:
        scheduled = self.schedule()
        available = self.stock - self.delivery - scheduled.used
        particle_pool = max(0, sum(available[pid] for pid in PARTICLE_IDS) - scheduled.used[PARTICLES])
        if include_equip:
            for req in self.equip_requests:
                if req.item == exclude_equip or req.remaining <= 0:
                    continue
                scoped = available.copy()
                for pid in PARTICLE_IDS:
                    scoped[pid] = min(scoped[pid], particle_pool)
                crafts = min(req.remaining, max_equipment_quantity(req.item, scoped, limit=req.remaining))
                if crafts <= 0:
                    continue
                part = plan_equipment(req.item, crafts, scoped)
                consumed = part.kept + part.used
                available.subtract(consumed)
                for key in list(available):
                    if available[key] <= 0:
                        del available[key]
                particle_pool = max(0, particle_pool - sum(consumed[pid] for pid in PARTICLE_IDS))
        if for_equipment:
            for pid in PARTICLE_IDS:
                available[pid] = min(available[pid], particle_pool)
        else:
            available[PARTICLES] = particle_pool
        return available

    def preview(self, item, quantity, *, kiln=False):
        return plan_items([Order(item, quantity)], self._available_stock(), kiln=kiln)

    def preview_equipment(self, item: int, quantity: int, *, exclude_item: int | None = None) -> Plan:
        available = self._available_stock(exclude_equip=exclude_item, for_equipment=True)
        return plan_equipment(item, quantity, available)

    def max_craftable(self, item: int, *, kiln: bool = False) -> int:
        return max_item_quantity(item, self._available_stock(), kiln=kiln, limit=MAX_QUANTITY)

    def max_forgeable(self, item: int, *, exclude_item: int | None = None) -> int:
        available = self._available_stock(exclude_equip=exclude_item, for_equipment=True)
        return max_equipment_quantity(item, available, limit=MAX_EQUIP_QUANTITY)

    def cancel_pending(self):
        self.requests.clear()
        self.equip_requests.clear()
        self.request_base.clear()
        self.wave_stock = None
        self.running.clear()
        self.running_buildings.clear()
        self.uncertain.clear()
        self.delivery.clear()
        self.delivery_orders.clear()
        self.deliver_after = 0
        self.delivery_kiln = None
        self.issued.clear()
        self.slots.clear()
        self.next_check = 0
        self.stale = True


def _counts(values):
    if not isinstance(values, dict):
        raise ValueError("Invalid inventory counts")
    return Counter({int(k): v for k, v in values.items()})


def _valid_amount(n):
    return type(n) is int and 0 < n <= MAX_QUANTITY


class TerminalStore:
    """Short transactions shared between the Qt thread and executor. Never hold a lock during game I/O."""

    def __init__(self, path: Path = HOME_TERMINAL_FILE):
        self.path = path
        self._lock = RLock()

    def read(self) -> TerminalState:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return TerminalState()
            if not isinstance(data, dict) or data.get("version") not in (1, 2):
                raise ValueError("Invalid terminal file")
            raw_equip_stock = data.get("equip_stock", {})
            raw_equip_requests = data.get("equip_requests", [])
            raw_buildings = data.get("running_buildings", {})
            if not isinstance(raw_buildings, dict):
                raise ValueError("Invalid running buildings")
            if not isinstance(raw_equip_stock, dict) or not isinstance(raw_equip_requests, list):
                raise ValueError("Invalid terminal data")
            try:
                equip_stock = {int(k): v for k, v in raw_equip_stock.items()}
                equip_requests = [EquipRequest(**r) for r in raw_equip_requests if isinstance(r, dict)]
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid terminal data") from error
            if len(equip_requests) != len(raw_equip_requests) or len(equip_stock) != len(raw_equip_stock):
                raise ValueError("Invalid terminal data")
            state = TerminalState(
                updated=data["updated"],
                wave_stock=_counts(data["wave_stock"]) if data.get("wave_stock") is not None else None,
                request_base=_counts(data.get("request_base", {})),
                running_buildings={int(k): v for k, v in raw_buildings.items()},
                slots=[Slot(**row) for row in data.get("slots", [])],
                next_check=data.get("next_check", 0),
                issued=data.get("issued", []),
                account=data.get("account", ""),
                saved_rules={
                    owner: {int(key): Rule(**value) for key, value in rules.items()}
                    for owner, rules in data.get("saved_rules", {}).items()
                },
                deliver_after=data.get("deliver_after", 0),
                delivery_orders=[Order(**row) for row in data.get("delivery_orders", [])],
                delivery_kiln=data.get("delivery_kiln"),
                equip_stock=equip_stock,
                equip_requests=equip_requests,
                stale=data["stale"],
                rules={int(key): Rule(**value) for key, value in data["rules"].items()},
                requests=[Request(**r) for r in data["requests"]],
                **{key: _counts(data[key]) for key in ("stock", "delta", "running", "uncertain", "delivery")},
            )
            try:
                # The GUI formats this value using the local system clock.
                time.localtime(state.updated)
            except (OSError, OverflowError, TypeError, ValueError) as error:
                raise ValueError("Invalid terminal timestamp") from error
            reserved = Counter()
            for order in state.delivery_orders:
                if type(order.item) is not int or order.item not in BACKPACK_ITEMS or not _valid_amount(order.quantity):
                    raise ValueError("Invalid delivery order")
                reserved[order.item] += order.quantity
            if (
                type(state.updated) not in (float, int)
                or state.updated < 0
                or type(state.stale) is not bool
                or type(state.deliver_after) is not int
                or (state.delivery_kiln is not None and type(state.delivery_kiln) is not bool)
                or state.deliver_after < 0
                or len(state.delivery_orders) > 15
                or (state.delivery_orders and reserved != state.delivery)
                or ("delivery_orders" in data and state.deliver_after not in (0, len(state.delivery_orders)))
                or not isinstance(state.account, str)
                or state.account in state.saved_rules
                or len({row.id for row in state.slots}) != len(state.slots)
                or any(
                    not isinstance(row.id, str) or not row.id or row.baseline != state.updated for row in state.slots
                )
                or not isinstance(state.issued, list)
                or any(k not in TERMINAL_RECIPES for k in state.issued)
                or type(state.next_check) not in (int, float)
                or not math.isfinite(state.next_check)
                or state.next_check < 0
                or any(
                    row.item not in TERMINAL_RECIPES
                    or not _valid_amount(row.quantity)
                    or type(row.observed) is not int
                    or row.observed < 0
                    or type(row.index) is not int
                    or not 0 <= row.index < 4
                    or HomeBuilding(row.building) not in TERMINAL_RECIPES[row.item].buildings
                    or not all(
                        type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (row.started, row.baseline)
                    )
                    for row in state.slots
                )
                or any(
                    k not in TERMINAL_RECIPES
                    or not _valid_amount(v.threshold)
                    or not _valid_amount(v.quantity)
                    or type(v.enabled) is not bool
                    or type(v.kiln) is not bool
                    for rules in (state.rules, *state.saved_rules.values())
                    for k, v in rules.items()
                )
                or any(
                    r.item not in TERMINAL_RECIPES
                    or (r.source == "board" and r.item in FOOD_PRIORITIES)
                    or type(r.quantity) is not int
                    or type(r.done) is not int
                    or type(r.kiln) is not bool
                    or type(r.awaiting_baseline) is not bool
                    or (
                        r.baseline is not None
                        and (type(r.baseline) is not int or r.baseline < 0 or r.item in FOOD_PRIORITIES)
                    )
                    or r.quantity <= 0
                    or not 0 <= r.done <= r.quantity
                    or not isinstance(r.owner, str)
                    or r.source not in ("board", "manual", "rule", "queue", "equip")
                    for r in state.requests
                )
                or any(k not in BACKPACK_ITEMS or type(v) is not int for k, v in state.delta.items())
                or any(
                    k not in allowed or type(v) is not int or v < 0
                    for table, allowed in (
                        (state.stock, BACKPACK_ITEMS),
                        (state.wave_stock or {}, BACKPACK_ITEMS),
                        (state.request_base, BACKPACK_ITEMS),
                        (state.delivery, BACKPACK_ITEMS),
                        (state.running, TERMINAL_RECIPES),
                        (state.uncertain, TERMINAL_RECIPES),
                    )
                    for k, v in table.items()
                )
                or any(
                    type(k) is not int or k not in EQUIPMENT_TARGETS_BY_ID or type(v) is not int or v < 0
                    for k, v in state.equip_stock.items()
                )
                or len({r.item for r in state.equip_requests}) != len(state.equip_requests)
                or any(
                    type(r.item) is not int
                    or r.item not in EQUIPMENT_TARGETS_BY_ID
                    or type(r.quantity) is not int
                    or not (MIN_EQUIP_QUANTITY <= r.quantity <= MAX_EQUIP_QUANTITY)
                    or type(r.done) is not int
                    or not (0 <= r.done <= r.quantity)
                    or not (r.baseline is None or (type(r.baseline) is int and r.baseline >= 0))
                    or type(r.current) is not int
                    or r.current < 0
                    or type(r.checked) is not bool
                    or type(r.started) is not int
                    or r.started < 0
                    or type(r.in_flight) is not int
                    or not (0 <= r.in_flight <= 4)
                    or not isinstance(r.recipe, str)
                    or not isinstance(r.status, str)
                    for r in state.equip_requests
                )
            ):
                raise ValueError("Invalid terminal data")
            for item, buildings in state.running_buildings.items():
                if (
                    item not in state.running
                    or not isinstance(buildings, dict)
                    or not buildings
                    or any(
                        b not in TERMINAL_RECIPES[item].buildings or not _valid_amount(n) for b, n in buildings.items()
                    )
                ):
                    raise ValueError("Invalid running buildings")
            # Older files also stored completed requests. Drop them after validation.
            state.requests = state.pending
            # Older ledgers only identify the active building until the first full scan.
            for slot in state.slots:
                state.running.setdefault(slot.item, slot.quantity)
                state.running_buildings.setdefault(slot.item, {}).setdefault(slot.building, 1)
            if not state.has_item_work:
                # Old ledgers could retain issued rules after the last external receipt.
                state.issued.clear()
            if not state.delivery_orders:
                # Legacy v2 only recorded a count. Keep the reservation for a
                # manual board scan, never spend it on unidentified cards.
                state.deliver_after = 0
            if "delivery_kiln" not in data:
                state.delivery_kiln = next(
                    (r.kiln for r in state.requests if r.source == "board"), False if state.deliver_after else None
                )
            return state

    @contextmanager
    def _write_lock(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        lock = QLockFile(str(self.path) + ".lock")
        if not lock.tryLock(1000):
            raise BlockingIOError(str(self.path))
        try:
            yield
        finally:
            lock.unlock()

    @contextmanager
    def edit(self, *, account=None):
        with self._lock, self._write_lock():
            state = self.read()
            if account is not None and state.account != account:
                raise ValueError("Home account confirmation required")
            yield state
            self.path.parent.mkdir(exist_ok=True, parents=True)
            data = {
                "version": 2,
                "account": state.account,
                "saved_rules": {
                    owner: {k: asdict(v) for k, v in rules.items()} for owner, rules in state.saved_rules.items()
                },
                "issued": state.issued,
                "slots": [asdict(row) for row in state.slots],
                "next_check": state.next_check,
                "deliver_after": state.deliver_after,
                "delivery_orders": [asdict(order) for order in state.delivery_orders],
                "delivery_kiln": state.delivery_kiln,
                "updated": state.updated,
                "stale": state.stale,
                "rules": {k: asdict(v) for k, v in state.rules.items()},
                "requests": [asdict(r) for r in state.requests],
                "stock": state.stock,
                "delta": state.delta,
                "wave_stock": state.wave_stock,
                "request_base": state.request_base,
                "running": state.running,
                "running_buildings": state.running_buildings,
                "uncertain": state.uncertain,
                "delivery": state.delivery,
                "equip_stock": state.equip_stock,
                "equip_requests": [asdict(r) for r in state.equip_requests],
            }
            temp = None
            try:
                with NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
                    temp = Path(output.name)
                    output.write(json.dumps(data, separators=(",", ":"), allow_nan=False).encode())
                    output.flush()
                    os.fsync(output.fileno())
                temp.replace(self.path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


terminal_store = TerminalStore()
