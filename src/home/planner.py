"""Plan backpack item requests. No screenshots, clocks, or mutable inventory here."""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from itertools import combinations, product

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, ITEM_RECIPES, PARTICLE_IDS, TERMINAL_RECIPES
from src.data.home_recipes import ForgingRecipe, Ingredient, IngredientSlot

# The nine currencies are interchangeable and only visible in the kiln picker.
PARTICLES = -1


@dataclass(frozen=True, slots=True)
class Order:
    item: int
    quantity: int


@dataclass(frozen=True, slots=True)
class Batch(Order):
    inputs: tuple[tuple[int, int], ...]

    @property
    def recipe(self):
        return TERMINAL_RECIPES[self.item]

    @property
    def seconds(self):
        return self.recipe.seconds * self.quantity

    def available(self, stock):
        costs = Counter()
        for key, count in self.inputs:
            costs[key] += count
        return min([self.quantity, *(stock.get(i, 0) // cost for i, cost in costs.items())])


@dataclass(slots=True)
class Plan:
    used: Counter[int] = field(default_factory=Counter)
    missing: Counter[int] = field(default_factory=Counter)
    jobs: list[Batch] = field(default_factory=list)
    # Existing end products reserved for delivery, never used as ingredients.
    kept: Counter[int] = field(default_factory=Counter)
    targets: Counter[int] = field(default_factory=Counter)

    @property
    def production(self):
        result = Counter()
        for job in self.jobs:
            result[job.item] += job.quantity
        return result


@cache
def _food_choices(item):
    """A slot selects one stack for the entire batch. Unstarred sides have no weight."""
    recipe = TERMINAL_RECIPES[item]
    priority = FOOD_PRIORITIES.get(item)
    target = None if priority else BACKPACK_ITEMS[item].grade
    groups = [
        tuple(reversed(s.options)) if priority == "high" else s.options for s in recipe.ingredients if s.affects_quality
    ]
    choices = []
    for ingredients in product(*groups):
        if target and sum((o.grade - target) * o.count for o in ingredients):
            continue  # A fractional average can promote the output to another backpack ID.
        choices.append(ingredients)
    if target:
        choices.sort(key=lambda row: sum(abs(o.grade - target) * o.count for o in row))
    return tuple(choices)


@cache
def _mill_input(item):
    recipe = ITEM_RECIPES.get(item)
    if recipe and HomeBuilding.MILL in recipe.buildings:
        grade = BACKPACK_ITEMS[item].grade
        return next(o for o in recipe.ingredients[0].options if o.grade == grade)
    return None


def _constrained_mixture(rows, limits, needed):
    """Choose a row and bound how often it can be used in a complete plan."""
    capacities = [min(limits[o.item.item_id] for o in row) for row in rows]
    chosen, minimum, rank = 0, 0, None
    for slot in zip(*rows, strict=True):
        partners = defaultdict(list)
        for i, option in enumerate(slot):
            partners[option.item.item_id].append(i)
        spare = sum(limits[key] for key in partners) - needed
        if spare < 0:
            return None
        for key, matches in partners.items():
            # Even using every other grade in the slot leaves this many
            # servings that must use this grade. Prefer its scarcest matches.
            required = limits[key] - spare
            if required <= 0:
                continue
            slack = sum(capacities[i] for i in matches) - required
            if slack < 0:
                return None
            if rank is None or (len(matches), slack) < rank:
                rank = len(matches), slack
                chosen = matches[0]
                minimum = max(0, capacities[chosen] - slack)
    return chosen, minimum, capacities[chosen]


def _food_batches(item, quantity, available, buildings):
    """Choose whole batches on a copy. The regular recursion below books the actual costs."""
    choices = _food_choices(item)
    priority = item in FOOD_PRIORITIES
    mill = buildings is None or HomeBuilding.MILL in buildings
    stock = Counter(available)

    def cost(row, runs):
        # A crop can be needed both directly and as flour in the same dish.
        costs = Counter()
        for option in row:
            key = option.item.item_id
            needed = runs * option.count
            if mill and stock[key] < needed and (raw := _mill_input(key)):
                costs[raw.item.item_id] += (needed - stock[key]) * raw.count
                needed = stock[key]
            costs[key] += needed
        return costs

    def fits(row, runs):
        return all(stock[key] >= n for key, n in cost(row, runs).items())

    def servings(option):
        key = option.item.item_id
        raw = _mill_input(key) if mill else None
        extra = stock[raw.item.item_id] // raw.count if raw else 0
        return (stock[key] + extra) // option.count

    def capacity(row, limit):
        limit = min(limit, min(map(servings, row)))
        if fits(row, limit):
            return limit
        # Only a crop shared between slots can reduce this upper bound.
        if limit == 1 or not fits(row, 1):
            return 0
        low, high = 1, limit - 1
        while low < high:
            middle = (low + high + 1) // 2
            if fits(row, middle):
                low = middle
            else:
                high = middle - 1
        return low

    if priority:
        # Consume ready stacks in game order. Don't make more flour of the
        # first grade while another ready stack could supply the next batch.
        batches = []
        while quantity:
            best = None
            selected, limit = choices[0], quantity
            for row in choices:
                short = sum(max(0, n - stock[k]) for k, n in cost(row, 1).items())
                ready = [stock[o.item.item_id] // o.count for o in row]
                rank = short, ready.count(0)
                if best is None or rank < best:
                    best, selected = rank, row
                    limit = min(quantity, min((n for n in ready if n), default=quantity))
                if rank == (0, 0):
                    break
            count = capacity(selected, limit) or quantity
            batches.append((selected, count))
            stock.subtract(cost(selected, count))
            quantity -= count
        return batches

    # Try the same grade first, then mixtures needing the least extra milling.
    # Taking the maximum from one row can strand two complementary mixtures.
    rows = sorted(
        (row for row in choices if fits(row, 1)),
        key=lambda row: (row != choices[0], sum(max(0, o.count - stock[o.item.item_id]) for o in row)),
    )
    batches = []
    remaining = quantity
    for row in rows:
        if runs := capacity(row, remaining):
            batches.append((row, runs))
            remaining -= runs
            if not remaining:
                return batches
            stock.subtract(cost(row, runs))

    # A greedy split failed. If a slot has room for 20 servings and needs
    # all 20, each grade in it must be used. Resolve the grades with the
    # fewest partners first instead of enumerating all distributions.
    stock = Counter(available)
    options = {o.item.item_id: o for row in rows for o in row}

    def allocate(candidates, needed):
        nonlocal checks
        checks -= 1
        limits = {k: min(needed, servings(o)) for k, o in options.items()}
        viable = [row for row in candidates if all(limits[o.item.item_id] for o in row)]
        if not viable or not (bounds := _constrained_mixture(viable, limits, needed)):
            return None
        index, minimum, maximum = bounds
        chosen = viable.pop(index)
        for runs in range(capacity(chosen, maximum), minimum - 1, -1):
            if runs == needed:
                return [(chosen, runs)]
            if not checks or not viable:
                return None
            debit = cost(chosen, runs)
            stock.subtract(debit)
            rest = allocate(viable, needed - runs)
            stock.update(debit)
            if rest:
                return [(chosen, runs), *rest] if runs else rest
        return None

    if len(rows) > 1:
        # Bound backtracking on the GUI thread. If the first search exhausted
        # its budget, reverse tie breaks to explore a different allocation.
        for candidates in (rows, rows[::-1]):
            checks = 2048
            if alternative := allocate(candidates, quantity):
                return alternative
            if checks:
                break
    # Report missing materials at the requested grade. Never lower it.
    return [*batches, (choices[0], remaining)]


def plan_items(orders, stock, *, extra=True, kiln=False, buildings=None) -> Plan:
    """Reserve shared materials once. Manual requests specify additional units.

    A board order instead requests an absolute quantity including existing stock.
    Priority requests accept any grade from the same recipe.
    """
    available = Counter(stock)
    plan = Plan()
    for order in orders:
        if order.quantity <= 0:
            raise ValueError("Quantity must be positive")
        plan.targets[order.item] += order.quantity
    if not extra:
        plan.kept = available & plan.targets
        plan.targets -= plan.kept
        available -= plan.kept

    batches = Counter()

    def require(item, quantity, parents):
        if parents:
            used = min(available[item], quantity)
            if used:
                available[item] -= used
                plan.used[item] += used
                quantity -= used
        if not quantity:
            return
        recipe = TERMINAL_RECIPES.get(item)
        if (
            not recipe
            or item in parents
            or ((parents or not extra) and not kiln and HomeBuilding.ELEMENTAL_KILN in recipe.buildings)
            or (buildings is not None and not any(b in buildings for b in recipe.buildings))
        ):
            plan.missing[item] += quantity
            return
        if len(recipe.products) > 1:
            for row, runs in _food_batches(item, quantity, available, buildings):
                selected = iter(row)
                inputs = []
                for slot in recipe.ingredients:
                    option = next(selected) if slot.affects_quality else slot.options[0]
                    key = option.item.item_id
                    require(key, option.count * runs, parents | {item})
                    inputs.append((key, option.count))
                batches[item, tuple(inputs)] += runs
            return
        inputs = []
        for slot in recipe.ingredients:
            first = slot.options[0]
            if first.item.item_type == 10:
                key, cost = PARTICLES, first.count
                plan.used[key] += cost * quantity
                if key in stock:
                    short = max(0, cost * quantity - available[key])
                    if short:
                        plan.missing[key] += short
                    available[key] = max(0, available[key] - cost * quantity)
            elif slot.material_group:
                # Allocate interchangeable woods and herbs after all fixed costs.
                inputs.append(None)
                continue
            else:
                key, cost = first.item.item_id, first.count
                require(key, cost * quantity, parents | {item})
            inputs.append((key, cost))
        batches[item, tuple(inputs)] += quantity

    for item, quantity in sorted(plan.targets.items(), key=lambda pair: pair[0] in FOOD_PRIORITIES):
        require(item, quantity, set())

    for (item, inputs), quantity in batches.items():
        # Split only at a change of ingredient, never once per unit requested.
        while quantity:
            count = quantity
            chosen = list(inputs)
            costs = Counter()
            missing = Counter()
            for index, slot in enumerate(TERMINAL_RECIPES[item].ingredients):
                if inputs[index] is not None:
                    continue
                option = next(
                    (o for o in slot.options if available[o.item.item_id] - costs[o.item.item_id] >= o.count), None
                )
                if option is None:
                    first = slot.options[0]
                    missing[first.item.item_id] += first.count
                    chosen[index] = (first.item.item_id, first.count)
                    continue
                key = option.item.item_id
                chosen[index] = key, option.count
                costs[key] += option.count
                count = min(count, available[key] // costs[key])
            for key, cost in costs.items():
                available[key] -= count * cost
                plan.used[key] += count * cost
            for key, cost in missing.items():
                plan.missing[key] += count * cost
            plan.jobs.append(Batch(item, count, tuple(chosen)))
            quantity -= count
    return plan


def plan_orders(orders, stock, *, kiln=False, buildings=None):
    """Choose the most complete cards (at most 15), retaining board order on ties."""

    def candidate(cards):
        return plan_items(cards, stock, extra=False, kiln=kiln, buildings=buildings)

    possible = [o for o in orders if o.quantity > 0 and not candidate([o]).missing]
    for size in range(len(possible), 0, -1):
        for group in combinations(possible, size):
            plan = candidate(group)
            if not plan.missing:
                return list(group), plan
    return [], Plan()


def _binary_max(feasible: Callable[[int], bool], limit: int) -> int:
    if limit <= 0 or not feasible(1):
        return 0
    low = high = 1
    while high < limit:
        probe = min(limit, high * 2)
        if feasible(probe):
            low = high = probe
        else:
            high = probe
            break
    else:
        return low
    while low + 1 < high:
        mid = (low + high) // 2
        if feasible(mid):
            low = mid
        else:
            high = mid
    return low


def max_item_quantity(item: int, stock, *, kiln: bool = False, limit: int = 99999) -> int:
    """Return the maximum additional quantity of ``item`` craftable from ``stock``, including elemental particles."""
    if item not in TERMINAL_RECIPES or limit <= 0:
        return 0
    available = Counter(stock)
    if PARTICLES not in available:
        available[PARTICLES] = sum(available[pid] for pid in PARTICLE_IDS)
    return _binary_max(lambda n: not plan_items([Order(item, n)], available, kiln=kiln).missing, limit)


def _split_forging_slots(
    recipe: ForgingRecipe,
) -> tuple[list[IngredientSlot], list[Ingredient], list[IngredientSlot], list[IngredientSlot]] | None:
    particle_slots = [s for s in recipe.ingredients if all(o.item.item_type == 10 for o in s.options)]
    fixed_slots = [s.options[0] for s in recipe.ingredients if len(s.options) == 1 and s.options[0].item.item_type == 3]
    multi_slots = [
        s for s in recipe.ingredients if len(s.options) > 1 and all(o.item.item_type == 3 for o in s.options)
    ]
    if len(particle_slots) + len(fixed_slots) + len(multi_slots) != len(recipe.ingredients):
        return None
    raw_multi = [s for s in multi_slots if all(o.item.item_id not in TERMINAL_RECIPES for o in s.options)]
    craft_multi = [s for s in multi_slots if any(o.item.item_id in TERMINAL_RECIPES for o in s.options)]
    return particle_slots, fixed_slots, raw_multi, craft_multi


def _merge_forging_plan(target: Plan, part: Plan, remaining: Counter[int]) -> None:
    target.used.update(part.kept)
    target.used.update(part.used)
    target.jobs.extend(part.jobs)
    target.missing.update(part.missing)
    remaining.subtract(part.kept)
    remaining.subtract(part.used)


def _max_option_crafts(option: Ingredient, stock: Counter[int], limit: int) -> int:
    item_id = option.item.item_id
    count = option.count
    if limit <= 0:
        return 0
    if item_id not in TERMINAL_RECIPES:
        return min(limit, stock[item_id] // count)
    return _binary_max(
        lambda k: not plan_items([Order(item_id, k * count)], stock, extra=False, kiln=False).missing,
        limit,
    )


def _plan_craft_slots(
    fixed_orders: list[Order],
    craft_slots: list[IngredientSlot],
    quantity: int,
    remaining: Counter[int],
) -> Plan:
    """Solve craftable forging slots exactly so max/preview is strictly monotonic."""
    if not craft_slots:
        return plan_items(fixed_orders, remaining, extra=False, kiln=False) if fixed_orders else Plan()

    # After reserving fixed-slot inputs, evaluate exact convex breakpoints for each craftable multi-slot.
    rem_for_bounds = remaining
    if fixed_orders:
        fixed_probe = plan_items(fixed_orders, remaining, extra=False, kiln=False)
        if not fixed_probe.missing:
            rem_for_bounds = remaining.copy()
            rem_for_bounds.subtract(fixed_probe.kept)
            rem_for_bounds.subtract(fixed_probe.used)

    def slot_allocations(slot: IngredientSlot) -> list[list[Order]]:
        options = slot.options
        if len(options) == 2:
            o0, o1 = options
            c0, c1 = o0.count, o1.count
            s0, s1 = rem_for_bounds[o0.item.item_id], rem_for_bounds[o1.item.item_id]
            max0 = _max_option_crafts(o0, rem_for_bounds, quantity)
            max1 = _max_option_crafts(o1, rem_for_bounds, quantity)
            lo, hi = max(0, quantity - max1), min(quantity, max0)
            if lo <= hi:
                raw_k0 = {
                    lo,
                    hi,
                    s0 // c0,
                    (s0 + c0 - 1) // c0,
                    quantity - s1 // c1,
                    quantity - (s1 + c1 - 1) // c1,
                }
                ks = sorted(k for k in raw_k0 if lo <= k <= hi)
            else:
                raw_k0 = {
                    0,
                    quantity,
                    min(quantity, max0),
                    max(0, quantity - max1),
                    min(quantity, s0 // c0),
                    max(0, quantity - s1 // c1),
                }
                ks = sorted(k for k in raw_k0 if 0 <= k <= quantity)
            out: list[list[Order]] = []
            for k0 in ks:
                k1 = quantity - k0
                orders: list[Order] = []
                if k0:
                    orders.append(Order(o0.item.item_id, k0 * c0))
                if k1:
                    orders.append(Order(o1.item.item_id, k1 * c1))
                out.append(orders)
            return out

        # General bounded enumeration for 3+ craftable options in a single slot.
        caps = [_max_option_crafts(o, rem_for_bounds, quantity) for o in options]
        out = []

        def dfs(idx: int, left: int, acc: list[Order]) -> None:
            if len(out) >= 64:
                return
            if idx == len(options) - 1:
                if left <= caps[idx]:
                    row = [*acc, Order(options[idx].item.item_id, left * options[idx].count)] if left else list(acc)
                    out.append(row)
                return
            opt = options[idx]
            cap = min(left, caps[idx])
            s = rem_for_bounds[opt.item.item_id]
            choices = sorted({0, cap, s // opt.count, (s + opt.count - 1) // opt.count} & set(range(cap + 1)))
            for k in choices:
                next_acc = [*acc, Order(opt.item.item_id, k * opt.count)] if k else list(acc)
                dfs(idx + 1, left - k, next_acc)

        dfs(0, quantity, [])
        if not out:
            out.append([Order(options[0].item.item_id, quantity * options[0].count)])
        return out

    best_plan: Plan | None = None
    best_rank: tuple[int, int, int] | None = None
    for idx, combo in enumerate(product(*(slot_allocations(s) for s in craft_slots))):
        orders = list(fixed_orders)
        for part_orders in combo:
            orders.extend(part_orders)
        candidate = plan_items(orders, remaining, extra=False, kiln=False)
        rank = (candidate.missing.total(), candidate.production.total(), idx)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_plan = candidate
            if rank[:2] == (0, 0):
                break
    return best_plan if best_plan is not None else Plan()


def plan_forging(recipe: ForgingRecipe, quantity: int, stock) -> Plan:
    """Plan material consumption and exact recursive sub-crafting for ``quantity`` crafts of ``recipe``."""
    if quantity <= 0:
        raise ValueError("Quantity must be positive")
    split = _split_forging_slots(recipe)
    if split is None:
        return Plan()
    particle_slots, fixed_slots, raw_multi, craft_multi = split
    remaining = Counter(stock)
    plan = Plan()

    for slot in (*particle_slots, *raw_multi):
        need = quantity
        for opt in slot.options:
            item_id = opt.item.item_id
            have = min(need, remaining[item_id] // opt.count)
            if have:
                used = have * opt.count
                remaining[item_id] -= used
                plan.used[item_id] += used
                need -= have
                if not need:
                    break
        if need:
            first = slot.options[0]
            item_id = first.item.item_id
            total = first.count * need
            used = min(remaining[item_id], total)
            if used:
                remaining[item_id] -= used
                plan.used[item_id] += used
            plan.missing[item_id] += total - used

    fixed_orders = [Order(opt.item.item_id, opt.count * quantity) for opt in fixed_slots]
    if fixed_orders or craft_multi:
        _merge_forging_plan(plan, _plan_craft_slots(fixed_orders, craft_multi, quantity, remaining), remaining)
    return plan


def max_ready_forging_quantity(recipe: ForgingRecipe, stock, *, limit: int = 999) -> int:
    """Return the maximum number of ``recipe`` crafts immediately ready in ``stock`` without sub-crafting."""
    if limit <= 0:
        return 0
    available = Counter(stock)

    def feasible(n: int) -> bool:
        rem = Counter(available)
        for slot in recipe.ingredients:
            need = n
            for opt in slot.options:
                have = min(need, rem[opt.item.item_id] // opt.count)
                if have:
                    rem[opt.item.item_id] -= have * opt.count
                    need -= have
                    if not need:
                        break
            if need:
                return False
        return True

    return _binary_max(feasible, limit)


def max_forging_quantity(recipe: ForgingRecipe, stock, *, limit: int = 999) -> int:
    """Return the maximum number of ``recipe`` crafts supported by ``stock``, recursively crafting backpack inputs."""
    if limit <= 0:
        return 0
    split = _split_forging_slots(recipe)
    if split is None:
        return 0
    particle_slots, _, raw_multi, _ = split
    available = Counter(stock)
    upper = limit
    for slot in (*particle_slots, *raw_multi):
        upper = min(upper, sum(available[opt.item.item_id] // opt.count for opt in slot.options))
    if upper <= 0:
        return 0
    return _binary_max(lambda n: not plan_forging(recipe, n, available).missing, upper)


def forging_direct_intermediates(recipe: ForgingRecipe, quantity: int, stock) -> Counter[int]:
    """Return direct craftable ingredients of ``recipe`` that must be crafted for ``quantity`` feasible crafts."""
    plan = plan_forging(recipe, quantity, stock)
    if plan.missing:
        return Counter()
    direct_craftable = {
        opt.item.item_id
        for slot in recipe.ingredients
        for opt in slot.options
        if opt.item.item_type == 3 and opt.item.item_id in TERMINAL_RECIPES
    }
    production = plan.production
    return Counter({item_id: production[item_id] for item_id in direct_craftable if production[item_id] > 0})


def plan_equipment(item: int, quantity: int, stock) -> Plan:
    """Plan materials for ``quantity`` crafts of ``item`` using its highest-drop-rate forging recipe."""
    target = EQUIPMENT_TARGETS_BY_ID.get(item)
    if target is None or not target.candidates:
        raise ValueError(f"Invalid equipment target: {item}")
    plan = plan_forging(target.candidates[0].recipe, quantity, stock)
    plan.targets[item] = quantity
    return plan


def max_equipment_quantity(item: int, stock, *, limit: int = 999) -> int:
    """Return max craftable quantity for ``item`` using its highest-drop-rate forging recipe."""
    target = EQUIPMENT_TARGETS_BY_ID.get(item)
    if target is None or not target.candidates or limit <= 0:
        return 0
    return max_forging_quantity(target.candidates[0].recipe, stock, limit=limit)
