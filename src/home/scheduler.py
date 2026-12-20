"""Dispatch independent production batches and reconcile them with a single shared scan."""

import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.home.forge import ForgeRunner, ForgeRunResult, ForgeStatus
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.planner import (
    PARTICLES,
    Batch,
    forging_direct_intermediates,
    max_forging_quantity,
    max_ready_forging_quantity,
    plan_orders,
)
from src.home.production import ProductionPanel
from src.home.reading import HomeReadError
from src.home.terminal import MAX_QUANTITY, EquipRequest, Slot, terminal_store
from src.home.workshop import Workshop
from src.image.home_buildings import building_scroll_distance
from src.interaction.cloud_game import CloudInteraction


@dataclass(frozen=True)
class Visit:
    check_at: float = 0
    yielded: bool = False
    progressed: bool = False
    blocked: bool = False
    remaining: int = 0


def estimated_check(slots):
    # Jobs on one building are serial. Buildings work in parallel.
    ends = {}
    for slot in slots:
        batch = Batch(slot.item, slot.quantity, ())
        ends[slot.building] = max(ends.get(slot.building, 0), slot.started) + batch.seconds
    return max(ends.values(), default=0)


class TerminalRunner:
    def __init__(self, task, store=terminal_store):
        self.store = store
        self.issued = set()
        self.task = task
        self.nav = BuildingNavigator(task)
        self.locations = defaultdict(list)
        self.page = 0
        self.current = None

    def _index(self, jobs, *, exhaustive=False):
        needed = {b for job in jobs for b in job.recipe.buildings}
        self.nav.ensure_list()
        visible = Counter()
        cloud = isinstance(getattr(getattr(self.task, "executor", None), "interaction", None), CloudInteraction)
        previous = None
        seen = defaultdict(list)
        offset = 0
        for page in range(self.nav.MAX_SCROLLS):
            if page and self.nav.scroll(down=True):
                break
            self.page = page
            frame = self.nav.list_frame()
            # The cloud client can advance just 34 px per wheel event. A single
            # workshop must not become several matching candidates on resume.
            if cloud:
                if previous is not None:
                    distance = building_scroll_distance(previous, frame)
                    if distance is None:
                        seen.clear()
                        offset = 0
                    else:
                        offset += distance
                previous = frame.copy()
            for building in needed:
                cards = self.nav.cards(building, frame)
                # Overlapping pages may show the same card twice. Count only simultaneous matches.
                visible[building] = max(visible[building], len(cards))
                for target in cards.values():
                    if cloud:
                        x, y = target.center()
                        y += offset
                        if any(abs(x - a) < 12 and abs(y - b) < 14 for a, b in seen[building]):
                            continue
                        seen[building].append((x, y))
                    self.locations[building].append((page, target))
            if not exhaustive and all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                break
        self.task.log_info(f"Terminal building positions: { {b.value: len(v) for b, v in self.locations.items()} }")
        return visible

    def _close(self):
        if self.current:
            self.nav.close()
            self.current = None

    def _open(self, building, *, location=None):
        if location is None and self.current and self.current.building == building:
            return self.current
        self._close()
        page, target = location if location is not None else self.locations[building][0]
        self.nav.seek(self.page, page)
        self.page = page
        self.nav.open(building, target)
        self.current = Workshop(ProductionPanel(self.nav, building))
        return self.current

    def _finish_visit(self):
        self._close()
        self.nav.leave_list()
        if self.task.ui_ensure(page_home) is False:
            raise HomeReadError("Could not leave production")
        self.locations.clear()
        self.page = 0

    def refresh(self, *, collected=False, replenish=True):
        """A manual refresh always collects and reads the current backpack once."""
        state = self.store.read()
        if not collected and not state.has_item_work:
            self.issued.clear()
        current, _ = self._scan(state, collected=collected, replenish=replenish)
        return current

    def _scan(self, state, *, collected=False, replenish=True):
        def check_wave(current):
            if (
                current.updated != state.updated
                or current.stock != state.stock
                or current.wave_stock != state.wave_stock
                or current.running != state.running
                or current.running_buildings != state.running_buildings
                or current.slots != state.slots
                or current.uncertain != state.uncertain
            ):
                raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))

        with self.store.edit(account=state.account) as current:
            check_wave(current)
            current.stale = True
            self.issued.update(current.issued)
            self.issued.update(r.item for r in current.pending if r.source == "rule")
        if not collected:
            claim_home(self.task)
        counts = HomeInventory(self.task).scan()
        with self.store.edit(account=state.account) as current:
            check_wave(current)
            missing = current.snapshot(counts)
            if replenish:
                current.replenish(self.issued)
            # A backpack refresh can settle the last blocked request without a running wave.
            # Keep the runner's in-memory set until this operation itself returns.
            current.issued = sorted(self.issued) if current.has_item_work else []
        return current, missing

    def _particles(self, plan):
        if HomeBuilding.ELEMENTAL_KILN not in self.locations:
            return 0
        job = next(j for j in plan.jobs if any(k == PARTICLES for k, _ in j.inputs))
        return self._open(HomeBuilding.ELEMENTAL_KILN).particle_stock(job.recipe, plan.used[PARTICLES])

    def fulfil_orders(self, orders, *, kiln, followup=False):
        """The board has already harvested and submitted ready cards. Share its one baseline scan."""
        state = self.refresh(collected=True, replenish=False)
        if state.running:
            return 0
        if state.uncertain:
            raise HomeReadError(self.task.tr("上次开工结果不明，请核对生产槽后更新背包库存。"))
        accepted, plan = plan_orders(orders, state.stock, kiln=kiln)
        if plan.jobs:
            self._index(plan.jobs)
            stock = state.stock.copy()
            if plan.used[PARTICLES]:
                stock[PARTICLES] = self._particles(plan)
            if PARTICLES in stock or any(self.locations.keys().isdisjoint(j.recipe.buildings) for j in plan.jobs):
                accepted, plan = plan_orders(orders, stock, kiln=kiln, buildings=self.locations.keys())
            self._finish_visit()
        with self.store.edit() as state:
            state.order(plan.targets + plan.kept, kiln=kiln, followup=accepted if followup else ())
            state.replenish(self.issued)
        return len(accepted)

    def _reserve_start(self, item, count):
        with self.store.edit() as state:
            state.reserve_start(item, count)

    def _dispatch(self, jobs, available, visible):
        """Use only inputs physically present in this snapshot. Fill free slots before scanning again."""
        # Never consume and produce the same item between two scans. Only its
        # net change would be observable, hiding completed batches.
        fixed = [j for j in jobs if j.item not in FOOD_PRIORITIES]
        products = {j.item for j in fixed}
        pending = [j for j in fixed if all(key not in products for key, _ in j.inputs)]
        # Native priorities operate on the game's entire stock. Run competing
        # fixed batches first, then replan after collection. Keep the planned
        # order when a priority request spans several ingredient grades.
        occupied = products | {key for job in fixed for key, _ in job.inputs}
        for job in jobs:
            if job.item not in FOOD_PRIORITIES:
                continue
            affected = set(output_ids(job.item))
            affected.update(o.item.item_id for s in job.recipe.ingredients if s.affects_quality for o in s.options)
            if occupied.isdisjoint(affected):
                pending.append(job)
            occupied.update(affected)
        active = defaultdict(list)
        full = set()
        for _ in self.task.loop(3600, yield_frame=False):
            choices = [
                (j, [b for b in j.recipe.buildings if b in self.locations and b not in full])
                for j in pending
                if j.available(available)
            ]
            choices = [(j, bs) for j, bs in choices if bs]
            if not choices:
                return active
            job, buildings = min(choices, key=lambda pair: (len(pair[1]), -pair[0].seconds))
            building = min(buildings, key=lambda b: (len(active.get(b, ())), sum(b in bs for _, bs in choices), b))
            quantity = min(MAX_QUANTITY, job.available(available))
            if (limit := job.recipe.batch_limit) is not None:
                quantity = min(quantity, limit)
            worker = self._open(building)
            running = worker.enqueue(
                replace(job, quantity=quantity),
                before_start=lambda n, item=job.item: self._reserve_start(item, n),
            )
            if running is None:
                # Keep concurrent batches of the same building type on one queue.
                if building not in active and len(self.locations[building]) > 1:
                    self._close()
                    self.locations[building].pop(0)
                else:
                    full.add(building)
                continue
            count = running.batch.quantity
            with self.store.edit() as state:
                state.uncertain -= Counter({job.item: count})
                state.running[job.item] += count
                state.running_buildings.setdefault(job.item, {})[building.value] = visible[building]
                state.slots.append(Slot(building.value, running.slot, job.item, count, time.time(), state.updated))
                # Bound the first visit even for a very long production queue.
                state.next_check = min(estimated_check(state.slots), time.time() + 300)
                state.issued = sorted(self.issued)
            active[building].append(running)
            for key, cost in job.inputs:
                available[key] -= cost * count
            pending.remove(job)
            if job.quantity > count:
                pending.append(replace(job, quantity=job.quantity - count))
        return active

    def _can_replan(self, state):
        """Only inspect queues to prevent a duplicate start for an outstanding shortage."""
        jobs = [job for job in state.schedule().jobs if job.item in state.running]
        if not state.running.keys() <= {job.item for job in jobs}:
            return False
        visible = self._index(jobs, exhaustive=True)
        try:
            for job in jobs:
                # With no surviving slot or building record, any eligible type could have been used.
                required = state.running_buildings.get(job.item) or dict.fromkeys(job.recipe.buildings, 1)
                if any(visible[b] < count for b, count in required.items()):
                    return False
            for building, locations in self.locations.items():
                for location in locations:
                    if not self._open(building, location=location).idle():
                        return False
            return True
        finally:
            self._finish_visit()

    def _finish_wave(self, state, *, started=False, threshold=math.inf, should_yield=None):
        """Always scan on return, even if the original slots or ETA say work is outstanding."""
        if started:
            self._finish_visit()
            delay = state.next_check - time.time()
            if delay > threshold:
                return Visit(state.next_check)
            if should_yield and should_yield():
                return Visit(state.next_check, yielded=True)
            if delay > 0:
                self.task.sleep(min(10, delay))

        best = None
        stalls = 0
        for _ in self.task.loop(86400, yield_frame=False, raise_if_time_out=False):
            self.task.executor.check_enabled()
            state, missing = self._scan(state)
            if state.uncertain:
                raise HomeReadError(self.task.tr("上次开工结果不明，请核对生产槽后更新背包库存。"))
            if not missing:
                return Visit(progressed=True)
            if self._can_replan(state):
                with self.store.edit(account=state.account) as current:
                    if (
                        current.updated != state.updated
                        or current.running != state.running
                        or current.running_buildings != state.running_buildings
                        or current.uncertain
                    ):
                        raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
                    current.running.clear()
                    current.running_buildings.clear()
                    current.wave_stock = None
                return Visit(progressed=True)

            remaining = missing.total()
            interval = max(5, min(120, max(Batch(k, n, ()).seconds for k, n in missing.items()) / 2))
            self.task.log_info(f"Backpack shortfall: {dict(missing)}, recheck interval {interval:g}s")
            if should_yield:
                return Visit(time.time() + interval, remaining=remaining)
            if best is None or remaining < best:
                if best is not None and (session := vars(self.task).get("queue_context")):
                    session.progress()
                best, stalls = remaining, 0
            else:
                stalls += 1
                if stalls >= 6:
                    break
            self.task.sleep(interval)
        self.task.log_info(self.task.tr("已停止。下次运行时会继续处理已开工的批次。"))
        return Visit(remaining=state.running.total())

    def advance(self, *, threshold=math.inf, should_yield=None, refresh=False, allow_equip_prep=False):
        """Visit at most one production wave. A later visit rebuilds all UI coordinates."""
        state = self.store.read()
        if state.running:
            visit = self._finish_wave(state, threshold=threshold, should_yield=should_yield)
            if not allow_equip_prep:
                self._clear_equip_prep()
            return visit
        if not allow_equip_prep:
            self._clear_equip_prep()
            state = self.store.read()
        self.issued.update(state.issued)
        if refresh or (not state.uncertain and (not state.updated or state.stale)):
            state = self.refresh()
        if state.uncertain:
            raise HomeReadError(self.task.tr("上次开工结果不明，请核对生产槽后更新背包库存。"))
        plan = state.schedule()
        if not plan.jobs:
            if state.pending:
                self.task.log_warning(self.task.tr("原料不足，已保留请求。"))
            return Visit(blocked=bool(state.pending))
        visible = self._index(plan.jobs)
        available = state.stock - state.delivery
        if plan.used[PARTICLES]:
            available[PARTICLES] = self._particles(plan)
            plan = state.schedule(available[PARTICLES])
        active = self._dispatch(plan.jobs, available, visible)
        if not active:
            self._finish_visit()
            raise HomeReadError(self.task.tr("没有可用的建筑、空位或原料，已保留请求。"))
        return self._finish_wave(self.store.read(), started=True, threshold=threshold, should_yield=should_yield)

    def _forge_one(self, req: EquipRequest, reserved: Counter[int]) -> ForgeRunResult:
        target = EQUIPMENT_TARGETS_BY_ID[req.item]
        expected = req

        def save(result: ForgeRunResult, *, final: bool = False) -> None:
            nonlocal expected
            with self.store.edit() as state:
                entry = next((r for r in state.equip_requests if r.item == req.item), None)
                if entry is None or entry != expected or state.delivery != reserved:
                    raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
                # The initial notification precedes claim_home. Even an interrupted
                # forge can change the ordinary backpack and its next delta.
                state.stale = True
                if result.checked:
                    entry.current = state.equip_stock[req.item] = result.current_count
                    entry.checked = True
                if final and result.status is ForgeStatus.COMPLETED:
                    state.remove_equipment_request(req.item)
                    return
                if result.baseline is not None:
                    entry.baseline = result.baseline
                entry.done = min(entry.quantity, max(0, result.done))
                entry.started = req.started + result.started
                entry.in_flight = result.in_flight if not final or result.status is ForgeStatus.UNCONFIRMED else 0
                entry.recipe = result.active_recipe_key or ""
                entry.status = result.status.value
                expected = replace(entry)

        result = None
        try:
            result = ForgeRunner(self.task, reserved=reserved).run(
                target,
                (req.baseline or 0) + req.quantity,
                additional=req.quantity,
                baseline=req.baseline,
                done=req.done,
                on_progress=save,
            )
            save(result, final=True)
            return result
        finally:
            if result is None and expected.status == ForgeStatus.IN_PROGRESS.value:
                with self.store.edit() as state:
                    for entry in state.equip_requests:
                        if entry == expected:
                            entry.in_flight = 0
                            entry.status = ""
                            break

    @staticmethod
    def _has_craftable_equipment_intermediates(entry: EquipRequest, skip_recipes: set[str]) -> bool:
        target = EQUIPMENT_TARGETS_BY_ID[entry.item]
        for cand in target.candidates:
            if cand.recipe_key in skip_recipes:
                continue
            for slot in cand.recipe.ingredients:
                for option in slot.options:
                    if option.item.item_id in TERMINAL_RECIPES:
                        return True
        return False

    def _clear_equip_prep(self, owner: str | None = None) -> None:
        """Drop idle temporary equipment-prep requests without disturbing active waves."""
        if not any(r.source == "equip" and (owner is None or r.owner == owner) for r in self.store.read().requests):
            return
        with self.store.edit() as current:
            if current.running or current.uncertain:
                return
            kept = []
            for r in current.requests:
                if r.source == "equip" and (owner is None or r.owner == owner):
                    if r.item in current.request_base:
                        current.request_base[r.item] += r.done
                    continue
                kept.append(r)
            if len(kept) != len(current.requests):
                current.requests = kept
                retained = {k for r in kept for k in output_ids(r.item)}
                current.request_base = Counter({k: v for k, v in current.request_base.items() if k in retained})

    def _prepare_equipment_materials(
        self,
        req: EquipRequest,
        *,
        skip_recipes: set[str],
        allow_refresh: bool,
    ) -> tuple[bool, bool]:
        """Craft missing intermediate backpack inputs for ``req`` before or between forge waves."""
        owner = f"equip:{req.item}"
        self._clear_equip_prep(owner)
        state = self.store.read()
        if state.uncertain or state.running:
            return False, False
        if not state.updated or state.stale:
            if not allow_refresh or not self._has_craftable_equipment_intermediates(req, skip_recipes):
                return False, False
            state = self.refresh(replenish=False)
        if state.uncertain or state.running:
            return False, False
        entry = next((r for r in state.equip_requests if r.item == req.item), None)
        if entry is None or entry.remaining <= 0:
            return False, False

        available = state._available_stock(for_equipment=True, include_equip=False)
        target = EQUIPMENT_TARGETS_BY_ID[entry.item]
        chosen_needs: Counter[int] = Counter()
        for cand in target.candidates:
            if cand.recipe_key in skip_recipes:
                continue
            ready = max_ready_forging_quantity(cand.recipe, available, limit=entry.remaining)
            if ready >= entry.remaining:
                return False, False
            craftable = max_forging_quantity(cand.recipe, available, limit=entry.remaining)
            if craftable <= ready:
                continue
            needs = forging_direct_intermediates(cand.recipe, craftable, available)
            if needs:
                chosen_needs = needs
                break
        if not chosen_needs:
            return False, False

        with self.store.edit() as current:
            if current.uncertain or current.running:
                return False, False
            if any(r.source == "equip" and r.owner == owner for r in current.pending):
                return False, False
            for item_id, qty in chosen_needs.items():
                current.request(item_id, qty, source="equip", kiln=False)
                current.requests[-1].owner = owner

        progressed = False
        try:
            for _ in self.task.loop(float("inf"), yield_frame=False):
                self.task.executor.check_enabled()
                visit = self.advance(allow_equip_prep=True)
                if visit.remaining:
                    return progressed, True
                if visit.progressed:
                    progressed = True
                    continue
                break
        finally:
            self._clear_equip_prep(owner)
        return progressed, False

    def _run_equipment(self) -> bool:
        for req in self.store.read().equip_requests:
            self.task.executor.check_enabled()
            skip_recipes: set[str] = set()
            prepared_skip: frozenset[str] | None = None
            if req.baseline is None:
                progressed, paused = self._prepare_equipment_materials(
                    req, skip_recipes=skip_recipes, allow_refresh=False
                )
                if paused:
                    return False
                if progressed:
                    prepared_skip = frozenset(skip_recipes)
            for _ in self.task.loop(float("inf"), yield_frame=False):
                self.task.executor.check_enabled()
                state = self.store.read()
                current = next((r for r in state.equip_requests if r.item == req.item), None)
                if current is None:
                    break
                if any(r.needs_review for r in state.equip_requests):
                    raise HomeReadError(self.task.tr("批次待核对"))
                result = self._forge_one(current, state.delivery)
                skip_recipes.update(result.locked_recipes)
                if result.status is ForgeStatus.COMPLETED:
                    break
                if result.status is ForgeStatus.OUT_OF_MATERIALS:
                    if result.started > 0:
                        prepared_skip = None
                    current_skip = frozenset(skip_recipes)
                    if prepared_skip != current_skip:
                        progressed, paused = self._prepare_equipment_materials(
                            current, skip_recipes=skip_recipes, allow_refresh=True
                        )
                        if paused:
                            return False
                        if progressed:
                            prepared_skip = current_skip
                            continue
                    self.task.log_warning(f"{result.equipment.item.name}: {self.task.tr(result.status.value)}")
                    break
                if result.status in (ForgeStatus.RECIPE_LOCKED, ForgeStatus.RECIPE_NOT_FOUND):
                    self.task.log_warning(f"{result.equipment.item.name}: {self.task.tr(result.status.value)}")
                    break
                raise HomeReadError(self.task.tr(result.status.value))
        return True

    def run(self, *, refresh=False, include_equipment=True) -> bool:
        """Return False when an unfinished confirmed wave needs another visit."""
        self._clear_equip_prep()
        state = self.store.read()
        if include_equipment and any(r.needs_review for r in state.equip_requests):
            if state.running:
                self._finish_wave(state)
                self._clear_equip_prep()
            raise HomeReadError(self.task.tr("批次待核对"))
        if refresh or state.has_item_work or state.deliver_after:
            for _ in self.task.loop(float("inf"), yield_frame=False):
                self.task.executor.check_enabled()
                visit = self.advance(refresh=refresh)
                refresh = False
                if visit.remaining:
                    return False
                if not visit.progressed:
                    break
        return not include_equipment or self._run_equipment()
