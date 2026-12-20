import json
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import cv2
from ok import TaskDisabledException, og
from ok.core.start_controller import StartController
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import NumberBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.table import Table
from ok.ui.qt.tasks.tasks_page import task_status, visible_tasks
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QFocusEvent, QKeyEvent, QPixmap
from PySide6.QtWidgets import QApplication, QLineEdit, QListView, QMenu

from src.config import config
from src.core.i18n import ensure_mo_compiled, load_catalogs, mo_path_for, read_mo
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import (
    EQUIPMENT_OPTION_GROUPS,
    EQUIPMENT_OPTION_LABELS,
    EQUIPMENT_RARITIES,
    EQUIPMENT_SLOTS,
    EQUIPMENT_TARGETS,
    EQUIPMENT_TARGETS_BY_ID,
    FORGING_OPTION_GROUPS,
    FORGING_OPTION_LABELS,
    UNSET_EQUIPMENT_GROUPS,
    EquipmentTarget,
)
from src.data.home_orders import (
    BACKPACK_ITEMS,
    FOOD_PRIORITIES,
    ITEM_BAG_CATEGORIES,
    ITEM_RARITIES,
    ITEM_RECIPES,
    TERMINAL_BUILDINGS,
    TERMINAL_RECIPES,
    output_ids,
)
from src.gui.home_item_grid import (
    KEY,
    SearchableChoiceBox,
    backpack_item_name,
    format_graded_name,
    icon_path,
    icon_store,
    item_icon,
    matches_item,
)
from src.gui.home_terminal_tab import HomeTerminalTab
from src.home.forge import ForgeRunner, ForgeRunResult, ForgeStatus
from src.home.orders.board import BoardScan
from src.home.planner import PARTICLES, Batch, Order, plan_items
from src.home.production import QUEUE_CAPACITY, BatchUnconfirmed
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import (
    MAX_EQUIP_QUANTITY,
    EquipRequest,
    Rule,
    Slot,
    TerminalState,
    TerminalStore,
    terminal_store,
)
from src.home.workshop import Running
from src.image.home_recipes import product_grade
from src.interaction.mouse import InputFocusError
from src.patches.cascade_dropdown_patch import GroupedDropDownEditor
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Scheduler, State
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.queue_members import MemberSession, ReviewRequired

WOOD, BOARD, CARVING = 300000, 350000, 1200001
STONE, BRICK = 301000, 351000
MEATBALLS = 9004201
HIGH, LOW = (
    next(k for k, v in FOOD_PRIORITIES.items() if v == mode and MEATBALLS in output_ids(k)) for mode in ("high", "low")
)
SWORD, CLOUD_RING, GOLD_BLADE = 50016, 50045, 50144


class TerminalPlanningTests(unittest.TestCase):
    def test_only_graded_recipes_offer_two_priorities_without_creating_stacks(self):
        recipes = {r.recipe_id for r in ITEM_RECIPES.values() if len(r.products) > 1}
        self.assertEqual(len(FOOD_PRIORITIES), 2 * len(recipes))
        self.assertEqual(set(FOOD_PRIORITIES).intersection(BACKPACK_ITEMS), set())
        for mode in ("high", "low"):
            self.assertEqual({TERMINAL_RECIPES[k].recipe_id for k, v in FOOD_PRIORITIES.items() if v == mode}, recipes)
        for key in FOOD_PRIORITIES:
            self.assertTrue(all(ITEM_RECIPES[k] is TERMINAL_RECIPES[key] for k in output_ids(key)))

    def test_exact_weighted_average_prefers_matching_stacks_then_splits(self):
        same = {1400504: 2, 1400404: 4, 1400304: 2, 400604: 2}
        mixed = {1400505: 2, 1400403: 4, 1400304: 2, 400605: 2}
        stock = Counter(same) + Counter(mixed)
        self.assertEqual(plan_items([Order(9001404, 1)], stock).used, same)
        plan = plan_items([Order(9001404, 2)], stock)
        self.assertEqual(plan.jobs, [Batch(9001404, 1, tuple(row.items())) for row in (same, mixed)])
        self.assertEqual(plan.used, stock)
        self.assertFalse(plan.missing)
        # The panel shows three stars for 3.6, with a chance to promote.
        self.assertTrue(plan_items([Order(9001403, 1)], {1400502: 2, 1400404: 4, 1400305: 2, 400603: 2}).missing)

    def test_ungraded_sides_are_required_but_excluded_from_the_average(self):
        stock = {1400603: 4, 1400104: 6, 1400205: 4, 308000: 1}
        self.assertEqual(plan_items([Order(9002604, 1)], stock).used, stock)
        stock.pop(308000)
        self.assertEqual(plan_items([Order(9002604, 1)], stock).missing, {308000: 1})

    def test_two_complementary_mixtures_can_replace_a_stranded_same_grade_batch(self):
        stock = {400201: 1, 400202: 1, 400501: 1, 400502: 1, 400702: 1, 400703: 2}
        plan = plan_items([Order(9004202, 2)], stock)
        self.assertFalse(plan.missing)
        self.assertEqual(plan.used, Counter(stock) - Counter({400702: 1}))
        self.assertEqual(plan.production, {9004202: 2})

    def test_tight_four_slot_inventory_uses_all_twenty_exact_servings(self):
        # Each row is the count of full servings available per grade.
        stock = {}
        for base, cost, counts in (
            (1400500, 2, (3, 5, 5, 2, 5)),
            (1400400, 4, (1, 4, 10, 5, 0)),
            (1400300, 2, (3, 5, 9, 3, 0)),
            (400600, 2, (3, 3, 2, 6, 6)),
        ):
            stock.update({base + i: cost * n for i, n in enumerate(counts, 1) if n})
        plan = plan_items([Order(9001403, 20)], stock)
        self.assertFalse(plan.missing)
        self.assertEqual(plan.used, stock)
        self.assertEqual(plan.production, {9001403: 20})
        for batch in plan.jobs:
            self.assertEqual(sum(BACKPACK_ITEMS[k].grade * cost for k, cost in batch.inputs), 3 * 10)

    def test_game_priority_uses_ready_flour_before_requesting_more_from_the_mill(self):
        bread = next(k for k, v in FOOD_PRIORITIES.items() if v == "high" and 9000101 in output_ids(k))
        plan = plan_items([Order(bread, 2)], {1400105: 6, 1400102: 6, 400105: 18})
        self.assertEqual(plan.used, {1400105: 6, 1400102: 6})
        self.assertEqual(plan.production, {bread: 2})
        self.assertEqual(plan_items([Order(bread, 1)], {400103: 18}).production, {1400103: 6, bread: 1})

    def test_mixed_recipe_can_mill_and_must_reserve_raw_ingredients_once(self):
        stock = {400701: 6, 400204: 4}
        self.assertEqual(plan_items([Order(9001703, 1)], stock).production, {1400301: 2, 9001703: 1})
        self.assertFalse(plan_items([Order(9001703, 1)], stock).missing)
        stock = {400701: 6, 306000: 2, 360005: 1}
        self.assertEqual(plan_items([Order(9005801, 1)], stock).missing, {400701: 2})
        stock[400701] = 8
        self.assertFalse(plan_items([Order(9005801, 1)], stock).missing)

    def test_priority_consumes_ready_stacks_in_game_order(self):
        low = {400201: 1, 400501: 1, 400701: 1}
        high = {400205: 1, 400503: 1, 400704: 1}
        stock = low | high
        for key, first, second in [(HIGH, high, low), (LOW, low, high)]:
            plan = plan_items([Order(key, 2)], stock)
            self.assertEqual(plan.jobs, [Batch(key, 1, tuple(s.items())) for s in (first, second)])
            self.assertFalse(plan.missing)
            self.assertEqual(plan.used, stock)
        self.assertEqual(plan_items([Order(LOW, 1), Order(MEATBALLS, 1)], stock).jobs[-1].inputs, tuple(high.items()))
        state = TerminalState()
        state.snapshot(stock)
        for key in (LOW, CARVING, MEATBALLS):
            state.request(key, 1)
        self.assertEqual(state.schedule().production, {MEATBALLS: 1, LOW: 1})

    def test_grade_specific_requests_take_their_stack_once_then_priorities_share_the_net_gain(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 7})
        state.request(MEATBALLS, 1)
        state.request(HIGH, 3)
        state.request(LOW, 1)
        state.running[HIGH] = 3
        state.snapshot({MEATBALLS: 8, 9004204: 2})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 2), (LOW, 0)])
        self.assertEqual(state.delta, {MEATBALLS: 1, 9004204: 2})
        state.snapshot({MEATBALLS: 9, 9004204: 3})
        self.assertFalse(state.unsettled)

    def test_priority_credits_both_requests_even_when_only_one_serving_was_started(self):
        state = TerminalState()
        state.rules[HIGH] = Rule(5, 2)
        state.snapshot({MEATBALLS: 2, 9004205: 3})
        state.replenish(set())
        self.assertFalse(state.pending)
        state.snapshot({MEATBALLS: 1, 9004205: 3})
        state.replenish(set())
        self.assertEqual(state.pending[0].item, HIGH)
        state.request(HIGH, 1)
        state.running[HIGH] = 1
        self.assertFalse(state.snapshot({MEATBALLS: 2, 9004205: 5}))
        self.assertFalse(state.unsettled)
        self.assertEqual(state.delta, {MEATBALLS: 1, 9004205: 2})

    def test_priority_uses_signed_total_across_all_grades_even_without_a_matching_start(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 3})
        state.request(HIGH, 2)
        state.snapshot({MEATBALLS: 1, 9004204: 3})
        self.assertEqual(state.pending[0].done, 1)
        state.snapshot({MEATBALLS: 1, 9004204: 4})
        self.assertFalse(state.pending)

    def test_one_stack_cannot_be_spent_on_both_fixed_and_flexible_requests(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 1})
        state.request(MEATBALLS, 1)
        state.request(HIGH, 2)
        state.running.update({MEATBALLS: 90, HIGH: 80})
        self.assertEqual(state.snapshot({MEATBALLS: 3}), {HIGH: 1})
        self.assertEqual((state.stock, state.delta), ({MEATBALLS: 3}, {MEATBALLS: 2}))
        self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 1)])
        self.assertEqual(state.snapshot({MEATBALLS: 3}), {HIGH: 1})
        self.assertFalse(state.snapshot({MEATBALLS: 4}))
        self.assertFalse(state.unsettled)

    def test_exact_request_after_a_grade_loss_owns_only_subsequent_gains(self):
        for start in (False, True):
            with self.subTest(start=start):
                state = TerminalState()
                state.snapshot({MEATBALLS: 3})
                state.request(HIGH, 3)
                state.snapshot({MEATBALLS: 1, 9004204: 3})
                state.request(MEATBALLS, 1)
                if start:
                    state.reserve_start(MEATBALLS, 1)
                state.snapshot({MEATBALLS: 1, 9004204: 3})
                self.assertEqual([r.done for r in state.pending], [1, 0])
                for _ in range(2):
                    state.snapshot({MEATBALLS: 2, 9004204: 3})
                    self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 1)])
                state.snapshot({MEATBALLS: 2, 9004204: 5})
                self.assertFalse(state.unsettled)

    def test_all_backpack_outputs_are_selectable_including_variants(self):
        self.assertEqual(len(ITEM_RECIPES), 324)
        for key, recipe in ITEM_RECIPES.items():
            with self.subTest(key=key):
                self.assertIn(key, BACKPACK_ITEMS)
                product = next(p for p in recipe.products if p.item.item_id == key)
                self.assertEqual(product.count, 1)
                plan = plan_items([Order(key, 3)], {})
                self.assertEqual(plan.production[key], 3)
                self.assertTrue(plan.missing)

    def test_exact_grade_does_not_spend_other_stacks(self):
        plan = plan_items([Order(9000102, 1)], {1400101: 100, 1400102: 4, 400102: 6})
        self.assertEqual(plan.used, {1400102: 4, 400102: 6})
        self.assertEqual(plan.production, {9000102: 1, 1400102: 2})
        self.assertFalse(plan.missing)
        frame = cv2.imread("ok_templates/home_recipes_cooking_shop_all_recipes_2_retake.png")
        assert frame is not None
        self.assertEqual(product_grade(frame), 1)
        self.assertEqual(product_grade(cv2.resize(frame, (1280, 720))), 1)

    def test_preview_is_extra_and_reserves_shared_materials(self):
        state = TerminalState()
        state.snapshot({CARVING: 50, BOARD: 3, WOOD: 6})
        self.assertEqual(state.preview(CARVING, 1).production, {CARVING: 1, BOARD: 2})
        self.assertEqual(state.preview(CARVING, 1).used, {WOOD: 6, BOARD: 3})
        self.assertFalse(state.requests)
        state.request(CARVING, 1)
        self.assertEqual(state.preview(BOARD, 1).missing, {WOOD: 3})
        self.assertEqual(state.stock, {CARVING: 50, BOARD: 3, WOOD: 6})

    def test_request_credit_and_shortfall_are_independent_of_started_quantity(self):
        for expected in (1, 4, 380, 99999):
            with self.subTest(expected=expected):
                state = TerminalState()
                state.snapshot({BOARD: 17, WOOD: 9})
                state.request(BOARD, 3)
                state.queue_order("next", BOARD, 4)
                state.running[BOARD] = expected
                self.assertEqual(state.snapshot({BOARD: 22}, verified_only=True), {BOARD: 2})
                self.assertEqual(state.stock, {BOARD: 22})
                self.assertEqual(state.delta, {BOARD: 5, WOOD: -9})
                self.assertEqual([(r.owner, r.done) for r in state.pending], [("next", 2)])
                self.assertFalse(state.snapshot({BOARD: 24}))
                self.assertEqual(state.delta, {BOARD: 7, WOOD: -9})
                self.assertFalse(state.unsettled)
                self.assertIsNone(state.wave_stock)
                self.assertFalse(state.request_base)

    def test_receiving_the_final_product_releases_all_its_unfinished_intermediates(self):
        state = TerminalState()
        state.snapshot({WOOD: 15, CARVING: 8})
        state.request(CARVING, 1)
        state.running[BOARD] = 500
        self.assertFalse(state.snapshot({WOOD: 15, CARVING: 9}))
        self.assertFalse(state.unsettled)
        self.assertEqual(state.delta, {CARVING: 1})

    def test_first_scan_never_credits_a_request_without_a_pre_start_snapshot(self):
        state = TerminalState()
        state.request(BOARD, 3)
        state.reserve_start(BOARD, 3)
        state.snapshot({BOARD: 8})
        self.assertEqual(state.pending[0].done, 0)
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.assertFalse(state.delta)

    def test_unknown_start_blocks_replay_only_while_the_real_shortfall_remains(self):
        state = TerminalState()
        state.snapshot({BOARD: 10, WOOD: 42})
        state.request(BOARD, 3)
        state.request(BOARD, 4)
        state.uncertain[BOARD] = 500
        state.snapshot({BOARD: 14})
        self.assertEqual(state.delta, {BOARD: 4, WOOD: -42})
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.assertEqual([(r.quantity, r.done) for r in state.requests], [(4, 1)])
        state.snapshot({BOARD: 11})
        self.assertEqual(state.pending[0].done, 0)
        state.snapshot({BOARD: 14})
        self.assertEqual(state.pending[0].done, 1)
        state.snapshot({BOARD: 17})
        self.assertFalse(state.unsettled)

    def test_reduced_stock_does_not_create_progress_when_recovered(self):
        state = TerminalState()
        state.snapshot({BOARD: 10})
        state.request(BOARD, 3)
        for count, done in ((7, 0), (10, 0), (12, 2), (11, 1), (12, 2)):
            state.snapshot({BOARD: count})
            self.assertEqual(state.pending[0].done, done)
        state.snapshot({BOARD: 13})
        self.assertFalse(state.pending)

    def test_start_uses_latest_pre_click_stock_including_losses_before_production(self):
        state = TerminalState()
        state.snapshot({BOARD: 10})
        state.request(BOARD, 3)
        state.snapshot({BOARD: 8})
        state.reserve_start(BOARD, 7)
        self.assertEqual(state.wave_stock, {BOARD: 8})
        state.snapshot({BOARD: 11})
        self.assertEqual(state.delta, {BOARD: 3})
        self.assertFalse(state.unsettled)

    def test_start_does_not_turn_a_grade_exchange_into_a_new_serving(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 2})
        state.request(HIGH, 2)
        state.snapshot({9004204: 2})
        state.reserve_start(HIGH, 1)
        state.snapshot({9004204: 2})
        self.assertEqual(state.pending[0].done, 0)
        state.snapshot({MEATBALLS: 2, 9004204: 2})
        self.assertFalse(state.unsettled)

    def test_flexible_start_after_loss_does_not_debit_an_exact_partial_receipt_twice(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 2, 9004204: 2})
        state.request(MEATBALLS, 3)
        state.request(HIGH, 2)
        state.snapshot({MEATBALLS: 3})
        state.reserve_start(HIGH, 1)
        state.snapshot({MEATBALLS: 3})
        self.assertEqual([r.done for r in state.pending], [1, 0])
        state.snapshot({MEATBALLS: 3, 9004204: 1})
        self.assertEqual([r.done for r in state.pending], [1, 1])

    def test_rules_use_strict_threshold_and_fixed_quantity_once_per_operation(self):
        state = TerminalState()
        state.rules = {BOARD: Rule(5, 2), BRICK: Rule(1, 3, False)}
        issued = set()
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 5})
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 1})
        state.replenish(issued)
        state.replenish(set())
        self.assertEqual([(r.item, r.quantity, r.source) for r in state.pending], [(BOARD, 2, "rule")])
        state.snapshot({BOARD: 3})
        state.replenish(issued)
        self.assertFalse(state.pending)
        state.replenish(set())
        self.assertEqual(len(state.pending), 1)

    def test_existing_requests_cover_order_deficit_and_keep_delivery_stock(self):
        state = TerminalState()
        state.snapshot({BOARD: 1, WOOD: 30})
        state.request(BOARD, 2)
        state.order({BOARD: 4}, kiln=False)
        self.assertEqual([(r.source, r.quantity) for r in state.pending], [("manual", 2), ("board", 1)])
        state.request(CARVING, 1)
        self.assertEqual(state.schedule().production, {BOARD: 8, CARVING: 1})
        state.snapshot({BOARD: 9, WOOD: 6})
        self.assertEqual(state.schedule().used, {BOARD: 5})
        self.assertEqual(state.stock[BOARD], 9)

    def test_board_recompute_preserves_only_current_deficit_and_other_owners(self):
        state = TerminalState()
        state.snapshot({BRICK: 3})
        state.request(BRICK, 2)
        state.request(BRICK, 1, "rule")
        state.queue_order("member", BRICK, 2)
        state.order({BRICK: 12}, kiln=True)
        self.assertEqual(state.pending[-1].remaining, 4)
        state.snapshot({BRICK: 4})
        state.order({BRICK: 9}, kiln=False)
        self.assertEqual(
            [(r.source, r.remaining) for r in state.pending], [("manual", 1), ("rule", 1), ("queue", 2), ("board", 1)]
        )
        self.assertFalse(state.pending[-1].kiln)
        state.order({}, kiln=False)
        self.assertEqual([r.source for r in state.pending], ["manual", "rule", "queue"])
        self.assertEqual(state.pending[-1].owner, "member")

    def test_replacing_partial_board_does_not_recycle_its_gain_into_manual_work(self):
        state = TerminalState()
        card = Order(BOARD, 70)
        state.snapshot({BOARD: 65})
        state.order({BOARD: 70}, kiln=False, followup=[card])
        state.request(BOARD, 1)
        state.snapshot({BOARD: 67})
        self.assertEqual(state.pending[0].done, 2)
        for _ in range(2):
            state.order({BOARD: 70}, kiln=False, followup=[card])
            state.snapshot({BOARD: 67})
            self.assertEqual(
                [(r.source, r.done, r.remaining) for r in state.pending], [("manual", 0, 1), ("board", 0, 2)]
            )
        state.snapshot({BOARD: 68})
        self.assertEqual([(r.source, r.remaining) for r in state.pending], [("board", 2)])
        state.snapshot({BOARD: 70})
        self.assertTrue(state.ready_to_deliver)
        self.assertFalse(state.pending)

    def test_removing_a_credited_board_keeps_only_the_flexible_requests_own_credit(self):
        state = TerminalState()
        state.snapshot({})
        state.order({MEATBALLS: 4}, kiln=False)
        state.request(HIGH, 3)
        stock = {MEATBALLS: 2, 9004204: 1}
        state.snapshot(stock)
        self.assertEqual([r.done for r in state.pending], [2, 1])
        state.order({}, kiln=False)
        state.snapshot(stock)
        self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 1)])

    def test_absolute_board_deficit_credits_other_owners_without_reordering_them(self):
        state = TerminalState()
        state.snapshot({BOARD: 68})
        state.queue_order("first", BOARD, 1)
        state.order({BOARD: 70}, kiln=True, followup=[Order(BOARD, 70)])
        state.snapshot({BOARD: 67})
        self.assertEqual([(r.owner, r.remaining) for r in state.pending], [("first", 1), ("", 2)])
        self.assertTrue(state.pending[-1].kiln)
        state.snapshot({BOARD: 68})
        self.assertEqual([r.remaining for r in state.pending], [1, 1])
        state.snapshot({BOARD: 69})
        self.assertEqual([(r.source, r.remaining) for r in state.pending], [("board", 1)])
        state.snapshot({BOARD: 70})
        self.assertTrue(state.ready_to_deliver)

    def test_board_initially_covered_by_manual_work_can_develop_a_shortfall_before_delivery(self):
        state = TerminalState()
        state.snapshot({BOARD: 68})
        state.request(BOARD, 2)
        state.order({BOARD: 70}, kiln=True)
        self.assertEqual([r.source for r in state.pending], ["manual"])
        state.snapshot({BOARD: 67})
        self.assertEqual([(r.source, r.remaining) for r in state.pending], [("manual", 2), ("board", 1)])
        self.assertTrue(state.pending[-1].kiln)
        self.assertFalse(state.deliver_after)
        state.snapshot({BOARD: 70})
        self.assertFalse(state.pending)
        state.snapshot({})
        self.assertFalse(state.pending)
        state.request(BOARD, 1)
        state.snapshot({})
        self.assertEqual([(r.source, r.remaining) for r in state.pending], [("manual", 1)])

    def test_cancel_clears_requests_and_reservations_preserving_rules(self):
        state = TerminalState()
        state.snapshot({})
        state.request(BOARD, 1)
        state.snapshot({BOARD: 1})
        state.rules[BRICK] = Rule(3, 5)
        state.order({BRICK: 3}, kiln=False)
        state.uncertain[BRICK] = 1
        state.running[BRICK] = 2
        state.cancel_pending()
        self.assertFalse(state.requests or state.uncertain or state.running or state.delivery)
        self.assertEqual(state.rules[BRICK].quantity, 5)
        self.assertTrue(state.stale)

    def test_chinese_only_phonetic_mixed_and_substring_search(self):
        for query in ("软木", "ruanmuban", "RMB", "ru木b", "rmuban", "mu b", "软m板"):
            self.assertTrue(matches_item("软木板", query, chinese=True), query)
        self.assertTrue(matches_item("軟木板", "rmb", chinese=True))
        self.assertTrue(matches_item("重建", "chongj", chinese=True))
        self.assertFalse(matches_item("软木板", "rmb", chinese=False))
        self.assertTrue(matches_item("Golden Wheat", "WHE", chinese=False))
        self.assertFalse(matches_item("软木板", "rmz", chinese=True))

    def test_equipment_requests_preserve_progress_decouple_snapshots_and_guard_rebind(self):
        state = TerminalState()
        state.equip_stock[CLOUD_RING] = 15
        state.request_equipment(CLOUD_RING, 2)
        self.assertEqual(len(state.equip_requests), 1)
        req = state.equip_requests[0]
        self.assertEqual(
            (req.item, req.quantity, req.done, req.baseline, req.current, req.checked),
            (CLOUD_RING, 2, 0, None, 15, True),
        )
        self.assertEqual(req.remaining, 2)

        # Regular backpack snapshot never clears or overwrites equip_stock / equip_requests
        state.snapshot({BOARD: 3})
        self.assertEqual(state.equip_stock[CLOUD_RING], 15)
        self.assertEqual(len(state.equip_requests), 1)

        # Updating quantity > done preserves baseline & done; quantity <= done starts a fresh +N cycle
        req.baseline = 15
        req.done = 1
        req.in_flight = 2
        req.status = "原材料不足"
        state.request_equipment(CLOUD_RING, 4)
        self.assertEqual((req.quantity, req.done, req.baseline, req.in_flight, req.status), (4, 1, 15, 0, ""))
        state.request_equipment(CLOUD_RING, 1)
        self.assertEqual((req.quantity, req.done, req.baseline), (1, 0, None))

        # Pending equipment requests block account rebind
        with self.assertRaisesRegex(ValueError, "Unsettled home requests"):
            state.rebind("account_b")

        # Cancel clears equip_requests while keeping observed equip_stock; rebind clears equip_stock
        state.cancel_pending()
        self.assertEqual(state.equip_requests, [])
        self.assertEqual(state.equip_stock, {CLOUD_RING: 15})
        state.rebind("account_b")
        self.assertEqual(state.equip_stock, {})
        self.assertEqual(state.account, "account_b")

    def test_particle_stock_counts_in_schedule_and_preview_without_starving_other_inputs(self):
        # 353005 (空铁锭) via kiln needs 39 elemental particles per unit (1+3+9+26=39).
        state = TerminalState()
        state.snapshot({303000: 162, 350006: 2, 700: 50, 705: 28})
        self.assertFalse(state.preview(353005, 2, kiln=True).missing)
        self.assertEqual(state.preview(353005, 3, kiln=True).missing[PARTICLES], 39)

        # A kiln request missing particles must not reserve shared raw ore in schedule() or preview().
        blocked = TerminalState()
        blocked.snapshot({303001: 30})
        blocked.request(303004, 10)
        plan = blocked.schedule()
        self.assertEqual(plan.missing[PARTICLES], 10)
        self.assertFalse(plan.used)
        self.assertEqual(blocked._available_stock()[303001], 30)


class StoreTests(unittest.TestCase):
    def test_store_persists_elemental_particle_stock_and_delta(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 6, 700: 100, 705: 250})
        loaded = self.store.read()
        self.assertEqual(loaded.stock[700], 100)
        self.assertEqual(loaded.stock[705], 250)
        with self.store.edit() as state:
            state.snapshot({WOOD: 6, 700: 140, 705: 200})
        self.assertEqual(self.store.read().delta, Counter({700: 40, 705: -50}))

    def test_priority_is_a_request_only_never_inventory_or_a_board_item(self):
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 4})
            state.rules[LOW] = Rule(8, 1)
            state.issued = [LOW]
            state.request(LOW, 1)
            state.uncertain[LOW] = 1
        self.assertEqual(self.store.read(), state)
        with self.assertRaises(ValueError):
            state.snapshot({HIGH: 1})
        with self.assertRaises(ValueError):
            state.request(HIGH, 1, "board")
        data = json.loads(self.store.path.read_text(encoding="utf-8"))
        for key in ("stock", "delta", "delivery"):
            self.store.path.write_text(json.dumps(data | {key: {HIGH: 1}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.store.read()

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = TerminalStore(Path(folder.name) / "home/terminal.json")

    def test_legacy_completed_requests_disappear_without_changing_partial_progress(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 8})
            state.rules[BOARD] = Rule(5, 2)
            state.request(BOARD, 4)
            state.snapshot({BOARD: 9})
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data.pop("request_base")
        data.pop("wave_stock")
        data["requests"][0].pop("baseline")
        data["requests"].insert(0, {"item": BRICK, "quantity": 2, "source": "rule", "done": 2})
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read().requests, [replace(r, baseline=None) for r in state.requests])
        with self.store.edit() as update:
            update.snapshot({BOARD: 12})
        saved = json.loads(self.store.path.read_text(encoding="utf8"))
        self.assertEqual(saved["requests"], [])
        self.assertEqual(self.store.read().rules, state.rules)

    def test_partial_restart_preserves_stock_and_original_baseline_without_recycling_gains(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 7})
            state.request(BOARD, 2)
            state.request(BOARD, 3)
            state.running[BOARD] = 20
            state.snapshot({BOARD: 10, BRICK: 5})
        with TerminalStore(self.store.path).edit() as state:
            self.assertEqual(state.stock, {BOARD: 10, BRICK: 5})
            self.assertEqual(state.wave_stock, {BOARD: 7})
            self.assertFalse(state.needs_refresh)
            state.request(BRICK, 1)
            state.snapshot({BOARD: 9, BRICK: 5})
            self.assertEqual([r.done for r in state.pending], [0, 0])
        with self.store.edit() as state:
            state.snapshot({BOARD: 10, BRICK: 5})
            self.assertEqual([r.done for r in state.pending], [1, 0])
            state.snapshot({BOARD: 12, BRICK: 6})
            self.assertFalse(state.unsettled)

    def test_later_exact_grades_cannot_take_a_previous_flexible_receipt_even_after_restart(self):
        with self.store.edit() as state:
            state.snapshot({})
            state.request(HIGH, 3)
            state.running[HIGH] = 3
            state.snapshot({MEATBALLS: 1})
            state.request(MEATBALLS, 1)
            state.queue_order("next", MEATBALLS, 1)
        for count, done in ((1, [1, 0, 0]), (0, [0, 0, 0]), (1, [1, 0, 0]), (2, [1, 0]), (2, [1, 0]), (3, [1])):
            with self.subTest(count=count), TerminalStore(self.store.path).edit() as state:
                state.snapshot({MEATBALLS: count})
                self.assertEqual([r.done for r in state.pending], done)
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 3, 9004204: 2})
            self.assertFalse(state.unsettled)

    def test_legacy_exact_request_preserves_an_existing_flexible_receipt_and_board_kiln(self):
        with self.store.edit() as state:
            state.snapshot({})
            state.request(HIGH, 3)
            state.snapshot({MEATBALLS: 1})
            state.order({MEATBALLS: 2}, kiln=True, followup=[Order(MEATBALLS, 2)])
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data.pop("delivery_kiln")
        for request in data["requests"]:
            request.pop("baseline")
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 1})
            self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 1), (MEATBALLS, 0)])
            state.snapshot({MEATBALLS: 2})
            self.assertTrue(state.ready_to_deliver)
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 1})
            self.assertTrue(state.pending[-1].kiln)
            self.assertEqual(state.pending[-1].remaining, 1)

    def test_armed_board_can_recover_a_lost_product_without_rearming_a_partial_delivery(self):
        cards = [Order(BOARD, 35), Order(BOARD, 35)]
        with self.store.edit() as state:
            state.snapshot({BOARD: 70})
            state.order({BOARD: 70}, kiln=True, followup=cards)
        with self.store.edit() as state:
            state.snapshot({BOARD: 69})
            self.assertEqual([(r.source, r.remaining, r.kiln) for r in state.pending], [("board", 1, True)])
            self.assertEqual(state.delivery_orders, cards)
            state.snapshot({BOARD: 70})
            self.assertTrue(state.ready_to_deliver)
            state.confirm_delivery(cards[0])
        with self.store.edit() as state:
            state.snapshot({BOARD: 34})
            self.assertFalse(state.pending or state.deliver_after)
            self.assertEqual(state.delivery_orders, cards[1:])

    def test_legacy_delivery_count_is_not_permission_to_click_an_unknown_card(self):
        with self.store.edit() as state:
            state.order({BRICK: 70}, kiln=False, followup=[Order(BRICK, 70)])
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data.pop("delivery_orders")
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read().deliver_after, 0)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})
        data["delivery_orders"] = [{"item": BRICK, "quantity": 71}]
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaises(ValueError):
            self.store.read()

    def test_atomic_roundtrip_and_failed_edit(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 26})
            state.snapshot({WOOD: 20})
            state.rules[BOARD] = Rule(15, 10)
            state.request(BOARD, 3)
            state.uncertain[BOARD] = 3
        self.assertEqual(TerminalStore(self.store.path).read(), state)
        with self.assertRaises(ValueError), self.store.edit() as update:
            update.snapshot({WOOD: -1})
        self.assertEqual(self.store.read(), state)
        self.store.path.write_text("broken", encoding="utf8")
        with self.assertRaises(ValueError), self.store.edit():
            self.fail("Corrupt state must not be overwritten")
        self.assertEqual(self.store.path.read_text(encoding="utf8"), "broken")

    def test_legacy_slots_identify_buildings_until_each_product_is_received_or_cancelled(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12, STONE: 6})
            state.request(BOARD, 2)
            state.request(BRICK, 1)
            state.slots = [
                Slot("workbench", 0, BOARD, 1, state.updated, state.updated),
                Slot("workbench", 1, BOARD, 1, state.updated, state.updated),
                Slot("furnace", 0, BRICK, 1, state.updated, state.updated),
            ]
        legacy = json.loads(self.store.path.read_text(encoding="utf8"))
        legacy.pop("running_buildings")
        self.store.path.write_text(json.dumps(legacy), encoding="utf8")
        with self.store.edit() as state:
            state.snapshot({WOOD: 6, STONE: 3, BOARD: 1, BRICK: 1})
        partial = self.store.read()
        self.assertFalse(partial.slots)
        self.assertEqual(partial.running_buildings, {BOARD: {"workbench": 1}})
        with self.store.edit() as state:
            state.cancel_pending()
        self.assertFalse(self.store.read().running_buildings)

    def test_reject_invalid_persisted_inputs_before_triggering_production(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 21})
            state.rules[BOARD] = Rule(5, 4)
        valid = json.loads(self.store.path.read_text(encoding="utf8"))
        for invalid in (
            {"delta": {BOARD: "5"}},
            {"request_base": {BOARD: -1}},
            {"requests": [{"item": BOARD, "quantity": 1, "source": "manual", "baseline": -1}]},
            {"requests": [{"item": HIGH, "quantity": 1, "source": "manual", "baseline": 2}]},
            {"delivery_kiln": "false"},
            {"wave_stock": {BOARD: -1}},
            {"wave_stock": "bad snapshot"},
            {"running_buildings": []},
            {"running_buildings": {BOARD: {"workbench": 1}}},
            {"running": {BOARD: 2}, "running_buildings": {BOARD: {"furnace": 1}}},
            {"running": {BOARD: 2}, "running_buildings": {BOARD: {"workbench": 0}}},
            {"rules": {BOARD: {"threshold": 5, "quantity": 4, "enabled": "false"}}},
            {"updated": -1},
            {"equip_stock": {str(BOARD): 1}},
            {"equip_stock": {str(CLOUD_RING): -1}},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 0}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": MAX_EQUIP_QUANTITY + 1}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "done": 3}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "baseline": -1}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "in_flight": 5}]},
            {
                "equip_requests": [
                    {"item": CLOUD_RING, "quantity": 1},
                    {"item": CLOUD_RING, "quantity": 2},
                ]
            },
        ):
            with self.subTest(invalid=invalid):
                self.store.path.write_text(json.dumps(valid | invalid), encoding="utf8")
                with self.assertRaises(ValueError):
                    self.store.read()

    def test_equipment_roundtrip_and_legacy_file_compatibility(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 10})
            state.equip_stock[SWORD] = 3
            state.request_equipment(CLOUD_RING, 2)
            state.equip_requests[0].baseline = 15
            state.equip_requests[0].done = 1
            state.equip_requests[0].current = 16
            state.equip_requests[0].checked = True
            state.equip_requests[0].recipe = "blazing_flame_guard_3"
        loaded = self.store.read()
        self.assertEqual(loaded.equip_stock, {SWORD: 3})
        self.assertEqual(len(loaded.equip_requests), 1)
        self.assertEqual(loaded.equip_requests[0].baseline, 15)
        self.assertEqual(loaded.equip_requests[0].done, 1)
        self.assertEqual(loaded.equip_requests[0].remaining, 1)

        # Legacy v2 file without equip_stock / equip_requests keys loads cleanly
        raw = json.loads(self.store.path.read_text(encoding="utf8"))
        raw.pop("equip_stock")
        raw.pop("equip_requests")
        self.store.path.write_text(json.dumps(raw), encoding="utf8")
        legacy = self.store.read()
        self.assertEqual(legacy.equip_stock, {})
        self.assertEqual(legacy.equip_requests, [])

    def test_stale_and_uncertain_orders_lock_baseline_without_crediting_historical_gains(self):
        # 1. Stale exact request locks baseline on first refresh (including across store persistence).
        with self.store.edit() as state:
            state.snapshot({BOARD: 10})
            state.stale = True
            state.request(BOARD, 3)
        loaded = self.store.read()
        self.assertTrue(loaded.pending[0].awaiting_baseline)
        with self.store.edit() as state:
            state.snapshot({BOARD: 15})
        after_first = self.store.read()
        self.assertEqual([(r.done, r.baseline, r.awaiting_baseline) for r in after_first.pending], [(0, 15, False)])
        with self.store.edit() as state:
            state.snapshot({BOARD: 18})
        self.assertFalse(self.store.read().pending)

        # 2. Historical gains still credit older fresh requests while locking the newer stale request.
        state = TerminalState()
        state.snapshot({BOARD: 10})
        state.request(BOARD, 2)
        state.stale = True
        state.request(BOARD, 3)
        state.snapshot({BOARD: 15})
        self.assertEqual([(r.quantity, r.done, r.baseline) for r in state.pending], [(3, 0, 15)])
        state.snapshot({BOARD: 18})
        self.assertFalse(state.pending)

        # 3. Stale FOOD_PRIORITIES request ignores historical gains alone and alongside open exact requests.
        state = TerminalState()
        state.snapshot({MEATBALLS: 10})
        state.request(MEATBALLS, 10)
        state.stale = True
        state.request(HIGH, 4)
        state.snapshot({MEATBALLS: 15})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(MEATBALLS, 5), (HIGH, 0)])
        state.snapshot({MEATBALLS: 20})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 0)])
        state.snapshot({MEATBALLS: 24})
        self.assertFalse(state.pending)

        # 4. Brand-new request placed while uncertain is not credited by historical gains either.
        state = TerminalState()
        state.snapshot({BOARD: 10})
        state.uncertain[BOARD] = 2
        state.request(BOARD, 2)
        state.snapshot({BOARD: 12})
        self.assertEqual([(r.done, r.baseline) for r in state.pending], [(0, 12)])

        # 5. Locking an exact awaiting_baseline request isolates historical gains in request_base
        # so a subsequent FOOD_PRIORITIES request cannot complete on zero-delta scans.
        state = TerminalState()
        state.snapshot({MEATBALLS: 10})
        state.stale = True
        state.request(MEATBALLS, 3)
        state.snapshot({MEATBALLS: 15})
        self.assertEqual([(r.item, r.done, r.baseline) for r in state.pending], [(MEATBALLS, 0, 15)])
        self.assertEqual(state.request_base[MEATBALLS], 15)
        state.request(HIGH, 1)
        state.snapshot({MEATBALLS: 15})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(MEATBALLS, 0), (HIGH, 0)])

        # 6. Locking an awaiting exact request still preserves partial credit on an older open priority request.
        state = TerminalState()
        state.snapshot({MEATBALLS: 10})
        state.request(HIGH, 5)
        state.stale = True
        state.request(MEATBALLS, 3)
        state.snapshot({MEATBALLS: 12})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(HIGH, 2), (MEATBALLS, 0)])
        self.assertEqual(state.request_base[MEATBALLS], 10)

    def test_particle_stock_counts_in_max_craftable_and_preview(self):
        state = TerminalState()
        # 303007 (空铁矿) via kiln uses 303004 (镜铁矿) x3 + PARTICLES x1.
        state.snapshot({303004: 12, 702: 1, 703: 2})
        self.assertEqual(state.max_craftable(303007, kiln=True), 3)
        self.assertEqual(state.preview(303007, 3, kiln=True).missing, {})
        self.assertEqual(state.preview(303007, 4, kiln=True).missing, {PARTICLES: 1})

    def test_max_forgeable_uses_highest_drop_rate_recipe_recursive_inputs_and_particles(self):
        state = TerminalState()
        # CLOUD_RING (50045) top recipe: 云棉布(313011)x5, 镜铁锭(353002)x5, 火元素微粒(702)x200, 黄玉(353007)x16, 蓝晶(353012)x8.
        # Provide raw 云棉(305902) for 云棉布 and raw 镜铁矿(303004)+木炭(350006) for 镜铁锭.
        state.snapshot({305902: 30, 303004: 30, 350006: 10, 702: 450, 353007: 32, 353012: 16})
        self.assertEqual(state.max_forgeable(CLOUD_RING), 2)
        plan = state.preview_equipment(CLOUD_RING, 2)
        self.assertFalse(plan.missing)
        self.assertEqual(plan.production, {313011: 10, 353002: 10})
        self.assertEqual(plan.used[702], 400)

    def test_forging_max_is_monotonic_when_adding_alternative_ingots(self):
        # 50137 (云啸风吟): 2-option craftable slot 镜铁锭(353002)x20 OR 空铁锭(353005)x10, both need 木炭(350006).
        base = {313011: 20, 703: 2000, 353007: 100, 353012: 100, 303018: 100, 303004: 60, 303007: 60, 350006: 20}
        state_zero = TerminalState()
        state_zero.snapshot(base)
        self.assertEqual(state_zero.max_forgeable(50137), 2)
        self.assertFalse(state_zero.preview_equipment(50137, 2).missing)

        for extra_mirror in (2, 10, 19, 20):
            with self.subTest(extra_mirror=extra_mirror):
                state_plus = TerminalState()
                state_plus.snapshot(base | {353002: extra_mirror})
                self.assertGreaterEqual(state_plus.max_forgeable(50137), 2)
                self.assertFalse(state_plus.preview_equipment(50137, state_plus.max_forgeable(50137)).missing)

    def test_kiln_and_multiple_equipment_requests_share_stock_and_particle_pool(self):
        # Total fire particles = 400. A pending kiln request for 353005 (空铁锭) x70 consumes 210 particles
        # (303007 x3 per ingot, 1 particle each), leaving 190 particles (< 200 needed for 1 CLOUD_RING).
        stock = {
            303004: 630,
            350006: 100,
            313011: 20,
            353002: 20,
            702: 400,
            353007: 64,
            353012: 32,
        }
        state = TerminalState()
        state.snapshot(stock)
        self.assertEqual(state.max_forgeable(CLOUD_RING), 2)
        state.request(353005, 70, kiln=True)
        self.assertEqual(state.max_forgeable(CLOUD_RING), 0)
        self.assertEqual(state.preview_equipment(CLOUD_RING, 1).missing[702], 10)

        # Conversely, pending equipment reserves particles and shared materials from kiln & other equipment.
        state = TerminalState()
        state.snapshot(stock)
        state.request_equipment(CLOUD_RING, 1)
        # 200 particles left -> kiln 353005 max drops from 70 (by 630 ore) to 66 (200 // 3).
        self.assertEqual(state.max_craftable(353005, kiln=True), 66)
        # Another equipment sharing 黄玉/蓝晶/火微粒 sees remaining pool, while editing CLOUD_RING excludes itself.
        self.assertEqual(state.max_forgeable(CLOUD_RING), 1)
        self.assertEqual(state.max_forgeable(CLOUD_RING, exclude_item=CLOUD_RING), 2)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        self.task = Mock(config={}, tr=str)
        self.task.loop.side_effect = lambda *a, **k: range(100)
        self.task.active_time.return_value = 1.0
        self.runner = TerminalRunner(self.task, self.store)
        self.claim = self.enterContext(patch("src.home.scheduler.claim_home"))
        self.scan = self.enterContext(patch("src.home.scheduler.HomeInventory")).return_value.scan
        self.worker = Mock()
        self.worker.idle.return_value = True
        self.worker.enqueue.side_effect = self._enqueue
        self.runner._open = Mock(return_value=self.worker)
        self.nav = Mock(MAX_SCROLLS=1)
        self.nav.cards.return_value = {(1, 0): Mock()}
        self.runner.nav = self.nav
        self.started = []

    def _enqueue(self, job, before_start):
        job = replace(job, quantity=min(3, job.quantity))
        before_start(job.quantity)
        self.started.append((job.item, job.quantity))
        return Running(job, 0, 0.0)

    def test_large_scarf_request_fills_workshop_slots_and_resumes_after_collection(self):
        fleece, scarf = 302012, 1200030
        with self.store.edit() as state:
            state.snapshot({fleece: 5000})
            state.request(scarf, 1000)

        def enqueue(job, before_start):
            slot = len(self.store.read().slots)
            if slot == QUEUE_CAPACITY:
                return None
            before_start(job.quantity)
            self.started.append((job.item, job.quantity))
            return Running(job, slot, 0.0)

        self.nav.cards.side_effect = lambda building, _: {(1, 0): Mock()} if building == HomeBuilding.WORKSHOP else {}
        self.worker.enqueue.side_effect = enqueue
        self.runner.advance(threshold=0)
        state = self.store.read()
        self.assertEqual([slot.quantity for slot in state.slots], [100] * 4)
        self.assertEqual(state.running, {scarf: 400})
        self.assertFalse(state.uncertain)
        self.assertEqual(state.pending[0].remaining, 1000)

        self.scan.side_effect = [{fleece: 3000, scarf: 400}, {fleece: 1000, scarf: 800}, {scarf: 1000}]
        self.assertTrue(self.runner.run())
        self.assertEqual(self.started, [(scarf, 100)] * 10)
        self.assertEqual(self.scan.call_count, 3)
        self.assertFalse(self.store.read().unsettled)

    def test_dispatch_requeues_the_remainder_using_the_actual_batch_size(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 21})
            state.request(BOARD, 7)
        # The recipe permits five per slot, but the game only accepts three.
        with patch.dict(TERMINAL_RECIPES, {BOARD: replace(ITEM_RECIPES[BOARD], batch_limit=5)}):
            self.runner.advance(threshold=0)
        self.assertEqual([c.args[0].quantity for c in self.worker.enqueue.call_args_list], [5, 4, 1])
        self.assertEqual(self.started, [(BOARD, 3), (BOARD, 3), (BOARD, 1)])
        self.assertEqual(self.store.read().running, {BOARD: 7})

    def test_missing_recipe_limit_still_respects_available_materials(self):
        job = Batch(BOARD, 5, ((WOOD, 3),))
        available = Counter({WOOD: 7})
        self.runner.locations[HomeBuilding.WORKSHOP] = [(0, Mock())]
        with patch.dict(TERMINAL_RECIPES, {BOARD: replace(job.recipe, batch_limit=None)}):
            self.runner._dispatch([job], available, {HomeBuilding.WORKSHOP: 1})
        self.assertEqual(self.started, [(BOARD, 2)])
        self.assertEqual(available, {WOOD: 1})

    def test_dependent_waves_merge_parallel_outputs_and_capped_batches(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 15, STONE: 6})
            state.request(CARVING, 1)
            state.request(BRICK, 2)
        self.scan.side_effect = [Counter({BOARD: 5, BRICK: 2}), Counter({CARVING: 1, BRICK: 2})]
        self.runner.run()
        self.assertCountEqual(self.started[:3], [(BOARD, 3), (BOARD, 2), (BRICK, 2)])
        self.assertEqual(self.started[3:], [(CARVING, 1)])
        self.assertEqual(self.claim.call_count, 2)
        self.assertEqual(self.scan.call_args_list, [call(), call()])
        result = self.store.read()
        self.assertFalse(result.pending)
        self.assertFalse(result.running)
        self.assertEqual(result.delta, {BOARD: -5, CARVING: 1})

    def test_replan_native_selection_after_fixed_batch_and_each_grade_change(self):
        with self.store.edit() as state:
            state.snapshot({400201: 2, 400501: 2, 400701: 2, 400205: 2, 400503: 2, 400704: 2})
            state.request(HIGH, 3)
            state.request(MEATBALLS, 1)
        self.scan.side_effect = [
            {400201: 1, 400501: 1, 400701: 1, 400205: 2, 400503: 2, 400704: 2, MEATBALLS: 1},
            {400201: 1, 400501: 1, 400701: 1, MEATBALLS: 1, 9004204: 2},
            {MEATBALLS: 2, 9004204: 2},
        ]
        self.runner.run()
        self.assertEqual(self.started, [(MEATBALLS, 1), (HIGH, 2), (HIGH, 1)])
        self.assertEqual(self.scan.call_count, 3)
        self.assertFalse(self.store.read().pending)

    def test_inventory_can_stop_after_one_scan_and_applying_rules(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 51})
            state.rules[BOARD] = Rule(50, 1)
        events = []
        self.claim.side_effect = lambda task: events.append("claim")

        def scan():
            events.append("scan")
            return Counter({WOOD: 3}) if len(events) == 2 else Counter({BOARD: 1})

        self.scan.side_effect = scan
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        task.config = {"自动开始制作": False}
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner) as runner:
            task.run()
        runner.assert_called_once_with(task)
        self.assertEqual(events, ["claim", "scan"])
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].item, BOARD)
        self.assertEqual(self.store.read().rules[BOARD], Rule(50, 1))

    def test_inventory_defaults_to_crafting_with_one_restock_per_run(self):
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(50, 1)
        self.scan.side_effect = [{WOOD: 6}, {WOOD: 3, BOARD: 1}]
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        self.assertIs(task.default_config["自动开始制作"], True)
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner):
            task.run()
        self.assertEqual(self.started, [(BOARD, 1)])
        self.assertEqual(self.scan.call_count, 2)
        self.assertFalse(self.store.read().pending)
        self.assertEqual(task.completed_runs, 1)

    def test_external_receipt_finishing_other_work_allows_restock_on_the_next_run(self):
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(100, 2)
            state.request(BRICK, 1)
        stock = {BOARD: 2, BRICK: 1, WOOD: 6}
        self.scan.side_effect = [{WOOD: 6}, {BOARD: 2}, stock, stock]
        self.runner.run(refresh=True)
        self.assertEqual(self.started, [(BOARD, 2)])
        self.assertEqual(self.store.read().issued, [BOARD])
        finished = TerminalRunner(self.task, self.store).refresh()
        self.assertFalse(finished.pending or finished.issued)
        next_run = TerminalRunner(self.task, self.store).refresh()
        self.assertEqual([(r.item, r.quantity, r.source) for r in next_run.pending], [(BOARD, 2, "rule")])

    def test_legacy_issued_rule_without_any_work_does_not_suppress_a_new_run(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 2})
            state.rules[BOARD] = Rule(100, 2)
            state.issued = [BOARD]
        self.scan.return_value = {BOARD: 2}
        state = self.runner.refresh()
        self.assertEqual([(r.item, r.source) for r in state.pending], [(BOARD, "rule")])

    def test_restock_survives_rebuilt_runners_until_the_last_external_receipt(self):
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(100, 2)
            state.request(BRICK, 1)
        self.scan.side_effect = [{}, {BOARD: 2}, {BOARD: 2}, {BOARD: 2, BRICK: 1}, {BOARD: 2, BRICK: 1}]
        self.runner.refresh()
        for _ in range(2):
            state = TerminalRunner(self.task, self.store).refresh()
            self.assertEqual([r.item for r in state.pending], [BRICK])
        self.assertFalse(self.runner.refresh().pending)
        self.assertEqual([r.item for r in self.runner.refresh().pending], [BOARD])

    def test_inventory_scans_without_waiting_for_slots_and_does_not_start_another_request(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3, STONE: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        with self.store.edit() as state:
            state.request(BRICK, 1)
        self.nav.ensure_list.reset_mock()
        self.scan.return_value = {BOARD: 1, STONE: 3}
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        task.config = {"自动开始制作": False}
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner):
            task.run()
        self.nav.ensure_list.assert_not_called()
        self.claim.assert_called_once()
        self.scan.assert_called_once()
        self.assertEqual(self.started, [(BOARD, 1)])
        result = self.store.read()
        self.assertFalse(result.running or result.slots or result.stale)
        self.assertEqual([r.item for r in result.pending], [BRICK])

    def test_refresh_on_restart_writes_partial_inventory_without_moving_the_baseline(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9, BOARD: 4})
            state.request(BOARD, 3)
        self.runner.advance(threshold=0)
        before = self.store.read()
        self.scan.side_effect = [{BOARD: 4}, {BOARD: 5}, {BOARD: 7}]
        for count in (4, 5):
            current = self.runner.refresh()
            self.assertEqual(current.wave_stock, before.stock)
            self.assertEqual(current.stock, {BOARD: count})
            self.assertEqual(current.pending[0].done, count - 4)
            self.assertFalse(current.stale)
        self.runner.run(refresh=True)
        self.assertEqual(self.started, [(BOARD, 3)])
        self.assertEqual(self.scan.call_count, 3)
        result = self.store.read()
        self.assertEqual(result.delta[BOARD], 3)
        self.assertFalse(result.unsettled)

    def test_confirmed_counts_without_slots_are_rechecked_without_restarting(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 4})
            state.request(BOARD, 2)
            state.running[BOARD] = 2
        self.scan.side_effect = [{BOARD: 5}, {BOARD: 6}]
        self.runner.run()
        self.assertEqual(self.scan.call_count, 2)
        self.nav.ensure_list.assert_not_called()
        self.worker.enqueue.assert_not_called()
        self.assertFalse(self.store.read().unsettled)

    def test_legacy_rejected_surplus_needs_a_fresh_scan_and_never_restarts_the_wave(self):
        # The old scan wrote the post-collection counts, cleared the slots
        # and credited the exact brick receipt, but rejected the extra boards.
        cards = [Order(BOARD, 4), Order(BRICK, 1)]
        with self.store.edit() as state:
            state.snapshot({BOARD: 1, WOOD: 9, STONE: 3})
            state.order({BOARD: 4, BRICK: 1}, kiln=False, followup=cards)
            state.requests = [r for r in state.requests if r.item != BRICK]
            state.running[BOARD] = 3
            state.stock = Counter({BOARD: 6, BRICK: 1})
            state.delta = Counter({BOARD: 5, WOOD: -9, BRICK: 1, STONE: -3})
        before = self.store.read()
        self.scan.side_effect = [{BOARD: 3, BRICK: 1}, {BOARD: 6, BRICK: 1}]
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 1)
        partial = self.store.read()
        self.assertEqual(partial.stock, {BOARD: 3, BRICK: 1})
        self.assertEqual(partial.wave_stock, {BOARD: 1, WOOD: 9, STONE: 3})
        self.assertEqual(partial.pending[0].done, 2)
        self.assertTrue(self.runner.advance().progressed)
        result = self.store.read()
        self.assertTrue(result.ready_to_deliver)
        self.assertEqual(result.delivery_orders, cards)
        self.assertFalse(result.pending or result.running)
        self.assertEqual(result.stock, before.stock)
        self.assertEqual(result.delta, before.delta)
        self.assertEqual(self.scan.call_count, 2)
        self.worker.enqueue.assert_not_called()

    def test_previous_gain_cannot_pay_for_a_new_slotless_wave(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 1, WOOD: 18})
            state.snapshot({BOARD: 6, WOOD: 9})
            state.order({BOARD: 9}, kiln=False, followup=[Order(BOARD, 9)])
            state.running[BOARD] = 3
        before = self.store.read()
        self.worker.idle.return_value = False
        self.scan.side_effect = [before.stock, {BOARD: 10}]
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 3)
        self.worker.idle.assert_called_once()
        self.assertEqual(self.store.read().wave_stock, before.stock)
        self.assertEqual(self.store.read().pending[0].done, 0)
        self.assertTrue(self.runner.advance().progressed)
        result = self.store.read()
        self.assertEqual(result.delta[BOARD], 4)
        self.assertTrue(result.ready_to_deliver)
        self.worker.enqueue.assert_not_called()

    def test_cancelled_revisit_keeps_the_wave_without_restarting(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)
        self.runner.advance(threshold=0)
        before = self.store.read()
        self.claim.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.runner.refresh()
        self.assertEqual(self.store.read(), replace(before, stale=True))
        self.scan.assert_not_called()
        self.assertEqual(self.started, [(BOARD, 3)])

    def test_queue_task_reports_only_improvements_in_actual_backpack_progress(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)
        self.runner.advance(threshold=0)
        session = self.task.queue_context = Mock()
        self.scan.side_effect = [{}, {BOARD: 1}, {BOARD: 1}, {BOARD: 2}, {BOARD: 3}]
        self.runner.run()
        self.assertEqual(session.progress.call_count, 2)
        self.assertFalse(self.store.read().unsettled)

    def test_changed_ledger_during_collection_does_not_credit_a_new_batch(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 1})
            state.running[BOARD] = 1

        def replace_wave():
            with self.store.edit() as state:
                state.running[BOARD] = 2
            return {BOARD: 3}

        self.scan.side_effect = replace_wave
        with self.assertRaisesRegex(HomeReadError, "运行记录已变化"):
            self.runner.refresh()
        after = self.store.read()
        self.assertEqual(after.running, {BOARD: 2})
        self.assertEqual(after.stock, {BOARD: 1})

    def test_mixed_wave_finishes_confirmed_work_and_keeps_unknown_start(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        with self.store.edit() as state:
            state.request(BRICK, 2)
            state.uncertain[BRICK] = 2
        self.scan.return_value = {BOARD: 1}
        with self.assertRaisesRegex(HomeReadError, "开工结果不明"):
            self.runner.run()
        result = self.store.read()
        self.assertFalse(result.running or result.slots)
        self.assertEqual(result.uncertain, {BRICK: 2})
        self.assertEqual([r.item for r in result.pending], [BRICK])
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_unconfirmed_forge_does_not_discard_or_restart_confirmed_items(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
            state.running[BOARD] = 1
            state.equip_requests.append(EquipRequest(CLOUD_RING, 1, status=ForgeStatus.UNCONFIRMED.value))
        self.scan.return_value = {BOARD: 1}
        with self.assertRaisesRegex(HomeReadError, ForgeStatus.UNCONFIRMED.value):
            self.runner.run()
        result = self.store.read()
        self.assertFalse(result.running or result.pending)
        self.assertTrue(result.equip_requests[0].needs_review)
        self.assertFalse(self.started)

    def test_unconfirmed_click_survives_restart_and_never_fakes_credit(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)

        def fail(job, before_start):
            before_start(job.quantity)
            raise BatchUnconfirmed()

        self.worker.enqueue.side_effect = fail
        with self.assertRaises(BatchUnconfirmed):
            self.runner.run()
        state = self.store.read()
        self.assertEqual(state.stock, {WOOD: 9})
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.scan.return_value = Counter({WOOD: 9})
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.worker.enqueue.assert_called_once()
        self.scan.return_value = Counter({BOARD: 3})
        self.runner.run(refresh=True)
        self.assertFalse(self.store.read().pending)
        self.worker.enqueue.assert_called_once()

    def test_busy_queue_without_gain_leaves_the_wave_resumable_without_a_new_start(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)
            state.request_equipment(CLOUD_RING, 1)
        self.worker.idle.return_value = False
        self.scan.return_value = Counter({WOOD: 9})
        with patch.object(self.runner, "_run_equipment") as forge:
            self.assertFalse(self.runner.run())
            forge.assert_not_called()
        self.assertEqual(self.store.read().running, {BOARD: 3})
        self.assertEqual(self.store.read().requests[0].done, 0)
        self.scan.return_value = {BOARD: 4}
        self.assertTrue(self.runner.run(include_equipment=False))
        self.assertFalse(self.store.read().pending or self.store.read().running)
        self.worker.enqueue.assert_called_once()

    def test_daily_summary_marks_unfinished_automatic_inventory_and_orders_as_failed(self):
        executor, app = Mock(), Mock(tr=str)
        daily = DailyTask(executor, app)
        order = HomeOrderTask(executor, app)
        inventory = HomeInventoryTask(executor, app)
        executor.onetime_tasks = [daily, order, inventory]
        keys = ["一键家园订单", "更新背包库存"]
        daily.config = {**dict.fromkeys(keys, True), "生成汇总文件": False}
        daily.ensure_main = Mock()
        daily.log_info = Mock()
        daily.screenshot = Mock()
        order.config = dict(order.default_config)
        inventory.config = dict(inventory.default_config)
        with self.store.edit() as state:
            state.snapshot({BOARD: 68})
            state.order({BOARD: 70}, kiln=False, followup=[Order(BOARD, 70)])
            state.running[BOARD] = 2
        self.scan.return_value = {BOARD: 68}
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            daily.run()
            assert daily.daily_runner is not None
            summary = daily.daily_runner.final_summary["per_round"][0]
            self.assertEqual(summary["failed"], keys)
            self.assertFalse(summary["success"])
            self.assertEqual(self.store.read().running, {BOARD: 2})
            self.assertEqual(inventory.completed_runs, 0)
            self.assertFalse(inventory.crafting)
            board.return_value.scan.assert_not_called()
            self.worker.enqueue.assert_not_called()

    def test_automatic_order_reports_failure_if_reserved_cards_are_still_short_of_materials(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 68})
            state.order({BOARD: 70}, kiln=False, followup=[Order(BOARD, 70)])
        self.scan.return_value = {BOARD: 68}
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            self.assertIs(HomeOrderTask.run(self.task), False)
            board.return_value.scan.assert_not_called()
        self.assertEqual(self.store.read().deliver_after, 1)

    def test_inventory_reports_blocked_crafting_only_when_automatic_production_is_requested(self):
        with self.store.edit() as state:
            state.request(BOARD, 2)
        self.scan.return_value = {}
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner):
            task.config = {"自动开始制作": True}
            self.assertIs(task.run(), False)
            self.assertEqual(task.completed_runs, 0)
            task.config = {"自动开始制作": False}
            self.assertIs(task.run(), True)
            self.assertEqual(task.completed_runs, 1)
        self.assertEqual(self.store.read().pending[0].remaining, 2)
        self.worker.enqueue.assert_not_called()

    def test_failed_scan_preserves_last_good_counts(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 18})
        self.scan.side_effect = HomeReadError()
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.assertEqual(self.store.read().stock, {WOOD: 18})
        self.assertTrue(self.store.read().stale)

    def test_order_issues_only_required_amount_and_shares_baseline(self):
        self.task.config = {"自动开始制作并提交": False}
        board = Mock()
        board.scan.side_effect = [BoardScan([Order(BRICK, 70)], 0), BoardScan([], 1)]
        self.scan.side_effect = [Counter({BRICK: 69, STONE: 3}), Counter({BRICK: 70})]
        with (
            patch("src.tasks.onetime.home_order_task.claim_home") as initial,
            patch("src.tasks.onetime.home_order_task.OrderBoard", return_value=board),
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
        ):
            HomeOrderTask.run(self.task)
        initial.assert_called_once_with(self.task)
        self.claim.assert_not_called()
        self.assertEqual(self.scan.call_count, 1)
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].quantity, 1)
        board.scan.assert_called_once_with(ordinary=False, on_submit=ANY)
        self.assertFalse(self.store.read().stale)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})
        self.assertEqual(self.store.read().deliver_after, 0)

    def test_auto_order_crafts_deficit_and_counts_only_confirmed_deliveries(self):
        card = Order(BRICK, 70)
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 1)
        self.scan.side_effect = [{BRICK: 69, STONE: 3}, {BRICK: 70}]

        def scan(*, ordinary=False, on_submit=None, planned=None, on_delivery=None):
            if planned is None:
                assert on_submit is not None
                on_submit(2)
                return BoardScan([card, Order(BRICK, 900)], 2)
            self.assertEqual(planned, [card])
            self.assertEqual(self.store.read().deliver_after, 0)
            self.assertEqual(self.store.read().stock, {BRICK: 70})
            assert on_delivery is not None
            on_delivery(card)
            return BoardScan([], 1)

        with (
            patch("src.tasks.onetime.home_order_task.claim_home") as initial,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
        ):
            board.return_value.scan.side_effect = scan
            HomeOrderTask.run(self.task)
        self.assertEqual(self.started, [(BRICK, 1)])
        initial.assert_called_once_with(self.task)
        self.claim.assert_called_once_with(self.task)
        self.assertEqual(self.scan.call_count, 2)
        self.assertEqual(board.return_value.scan.call_count, 2)
        self.task.info_set.assert_called_with("已提交订单", 3)
        state = self.store.read()
        self.assertFalse(state.delivery or state.pending or state.delivery_orders)
        self.assertTrue(state.stale)
        self.assertEqual(state.equip_requests, [EquipRequest(CLOUD_RING, 1)])

    def test_auto_order_leaves_unconfirmed_reservations_disarmed(self):
        card = Order(BRICK, 70)
        self.scan.return_value = {BRICK: 70}
        with (
            patch("src.tasks.onetime.home_order_task.claim_home"),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
        ):
            board.return_value.scan.side_effect = [BoardScan([card], 0), BoardScan([], 0)]
            with self.assertRaises(ReviewRequired):
                HomeOrderTask.run(self.task)
        self.assertFalse(self.started)
        state = self.store.read()
        self.assertTrue(state.stale)
        self.assertEqual(state.deliver_after, 0)
        self.assertEqual(state.delivery_orders, [card])
        self.assertEqual(state.delivery, {BRICK: 70})

    def test_order_delivers_a_received_end_product_while_the_intermediate_is_still_scheduled(self):
        card = Order(CARVING, 3)
        with self.store.edit() as state:
            state.snapshot({CARVING: 2, WOOD: 15})
            state.order({CARVING: 3}, kiln=False, followup=[card])
        self.runner.advance(threshold=0)
        self.assertEqual(self.store.read().running, {BOARD: 5})
        self.nav.ensure_list.reset_mock()
        self.scan.return_value = {CARVING: 3}

        def deliver(*, planned, on_delivery):
            self.assertEqual(planned, [card])
            ledger = self.store.read()
            self.assertFalse(ledger.running or ledger.pending or ledger.slots or ledger.next_check)
            self.assertEqual(ledger.delta, {CARVING: 1, WOOD: -15})
            on_delivery(card)
            return BoardScan([], 1)

        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = deliver
            HomeOrderTask.run(self.task)
        self.scan.assert_called_once()
        self.nav.ensure_list.assert_not_called()
        board.return_value.scan.assert_called_once()
        self.assertEqual(self.started, [(BOARD, 3), (BOARD, 2)])
        self.assertFalse(self.store.read().unsettled)

    def test_order_resumes_multiple_buildings_and_delivers_only_reserved_cards(self):
        cards = [Order(CARVING, 1), Order(BRICK, 1), Order(BRICK, 1)]
        with self.store.edit() as state:
            state.snapshot({WOOD: 15, STONE: 6})
            state.order({CARVING: 1, BRICK: 2}, kiln=False, followup=cards)
            state.request_equipment(CLOUD_RING, 1)
            state.running.update({BOARD: 5, BRICK: 2})
            state.slots = [
                Slot("workbench", 0, BOARD, 3, state.updated, state.updated),
                Slot("workbench", 1, BOARD, 2, state.updated, state.updated),
                Slot("furnace", 0, BRICK, 2, state.updated, state.updated),
            ]
            state.next_check = state.updated + 7200
        self.scan.side_effect = [{BOARD: 5, BRICK: 2}, {CARVING: 1, BRICK: 2}]

        def deliver(*, planned, on_delivery):
            self.assertEqual(planned, cards)
            self.assertEqual(self.store.read().deliver_after, 0)
            self.assertEqual(self.scan.call_count, 2)
            for card in planned:
                on_delivery(card)
            return BoardScan([], len(planned))

        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.claim_home") as premature,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = deliver
            HomeOrderTask.run(self.task)
        premature.assert_not_called()
        board.return_value.scan.assert_called_once()
        self.assertEqual(self.started, [(CARVING, 1)])
        self.task.info_set.assert_called_with("已提交订单", 3)
        state = self.store.read()
        self.assertFalse(state.pending or state.running or state.slots or state.delivery)
        self.assertEqual(state.equip_requests, [EquipRequest(CLOUD_RING, 1)])

    def test_order_restart_collects_before_using_a_previously_valid_snapshot(self):
        card = Order(BOARD, 70)
        with self.store.edit() as state:
            state.snapshot({WOOD: 6, BOARD: 68})
            state.order({BOARD: 70}, kiln=False, followup=[card])
        self.scan.return_value = {WOOD: 6, BOARD: 70}

        def deliver(*, planned, on_delivery):
            self.assertEqual(planned, [card])
            self.assertEqual(self.store.read().stock[BOARD], 70)
            on_delivery(card)
            return BoardScan([], 1)

        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = deliver
            HomeOrderTask.run(self.task)
        self.claim.assert_called_once_with(self.task)
        self.scan.assert_called_once()
        self.nav.ensure_list.assert_not_called()
        self.worker.enqueue.assert_not_called()
        board.return_value.scan.assert_called_once()
        self.assertFalse(self.store.read().unsettled)

    def test_replacement_after_inventory_loss_makes_the_full_absolute_order_deficit(self):
        card = Order(BOARD, 70)
        with self.store.edit() as state:
            state.snapshot({WOOD: 30, BOARD: 68})
            state.order({BOARD: 70}, kiln=False, followup=[card])
        self.scan.side_effect = [{BOARD: 67, WOOD: 24}, {BOARD: 69, WOOD: 15}, {BOARD: 70, WOOD: 15}]
        self.worker.idle.side_effect = [True, True, False]
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(self.store.read().pending[0].remaining, 3)
        visit = self.runner.advance(should_yield=lambda: False)
        self.assertEqual(visit.remaining, 1)
        self.assertFalse(self.store.read().ready_to_deliver)
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(self.started, [(BOARD, 2), (BOARD, 3)])
        self.assertTrue(self.store.read().ready_to_deliver)
        self.assertEqual(self.store.read().delivery_orders, [card])

    def test_failed_order_restart_scan_preserves_cards_without_spending_materials(self):
        card = Order(BOARD, 70)
        with self.store.edit() as state:
            state.snapshot({WOOD: 6, BOARD: 68})
            state.order({BOARD: 70}, kiln=False, followup=[card])
        self.scan.side_effect = HomeReadError("incomplete inventory")
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            self.assertRaisesRegex(HomeReadError, "incomplete inventory"),
        ):
            HomeOrderTask.run(self.task)
        self.worker.enqueue.assert_not_called()
        board.return_value.scan.assert_not_called()
        state = self.store.read()
        self.assertTrue(state.stale)
        self.assertFalse(state.running or state.uncertain)
        self.assertEqual(state.delivery_orders, [card])
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(state.pending[0].remaining, 2)

    def test_surplus_wave_followed_by_restart_keeps_all_cards_and_only_starts_missing_products(self):
        ingot, brick, fine, rough, ornament = 353005, 351001, 313002, 313001, 1200019
        painting, stove, sculpture = 1200007, 1200016, 1200008
        cards = [
            Order(painting, 35),
            Order(stove, 21),
            Order(fine, 73),
            Order(ornament, 60),
            Order(ornament, 60),
            Order(sculpture, 38),
            Order(rough, 280),
            Order(sculpture, 38),
        ]
        targets = Counter()
        for card in cards:
            targets[card.item] += card.quantity
        with self.store.edit() as state:
            state.snapshot({brick: 17, rough: 15, ornament: 3, stove: 3})
            state.order(targets, kiln=False, followup=cards)
            state.running.update({ingot: 380, brick: 73, fine: 178, rough: 265, ornament: 100 + 17})
            state.stale = True
        stock = {ingot: 432, brick: 100, fine: 195, rough: 312, ornament: 131, stove: 3}
        self.scan.side_effect = [stock, stock | {painting: 1}, targets]
        self.assertTrue(self.runner.advance().progressed)
        after = self.store.read()
        self.assertFalse(after.running or after.stale)
        self.assertEqual(after.stock, stock)
        self.assertEqual(after.delivery_orders, cards)
        self.assertEqual(after.deliver_after, 8)
        self.assertEqual(after.schedule().production, {painting: 35, stove: 18, sculpture: 76})

        def start(job, before_start):
            before_start(job.quantity)
            self.started.append((job.item, job.quantity))
            return Running(job, 0, 0.0)

        def deliver(*, planned, on_delivery):
            self.assertEqual(planned, cards)
            for card in planned:
                on_delivery(card)
            return BoardScan([], len(planned))

        self.worker.enqueue.side_effect = start
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.claim_home") as collect,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = deliver
            HomeOrderTask.run(self.task)
        collect.assert_not_called()
        board.return_value.scan.assert_called_once()
        self.assertCountEqual(self.started, [(painting, 34), (stove, 18), (sculpture, 76)])
        self.task.info_set.assert_called_with("已提交订单", 8)
        self.assertFalse(self.store.read().unsettled)

    def test_shortfall_keeps_reservations_and_never_enters_the_board_or_crafting(self):
        card = Order(BOARD, 2)
        with self.store.edit() as state:
            state.snapshot({WOOD: 6})
            state.order({BOARD: 2}, kiln=False, followup=[card])
            state.running[BOARD] = 2
        before = self.store.read()
        self.scan.return_value = {BOARD: 1}
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            for auto in (False, True):
                self.task.config = {"自动开始制作并提交": auto}
                HomeOrderTask.run(self.task)
                partial = self.store.read()
                self.assertEqual(partial.delivery, before.delivery)
                self.assertEqual(partial.wave_stock, before.stock)
                self.assertEqual(partial.stock, {BOARD: 1})
                self.assertEqual(partial.pending[0].remaining, 1)
                self.assertFalse(partial.ready_to_deliver)
            board.return_value.scan.assert_not_called()
        inventory = HomeInventoryTask(Mock(), Mock(tr=str))
        inventory.config = {"自动开始制作": False}
        with (
            patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner),
            patch.object(self.runner, "run") as run,
        ):
            inventory.run()
            run.assert_not_called()
        self.assertEqual(inventory.completed_runs, 1)
        self.worker.enqueue.assert_not_called()

    def test_order_with_auto_off_finishes_only_existing_wave_before_reading_board(self):
        self.task.config = {"自动开始制作并提交": False}
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        self.scan.return_value = {BOARD: 1, STONE: 3}

        def scan(**kwargs):
            self.assertFalse(self.store.read().unsettled)
            return BoardScan([Order(BRICK, 1)], 0)

        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.claim_home") as premature,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = scan
            HomeOrderTask.run(self.task)
        premature.assert_not_called()
        self.assertEqual(self.started, [(BOARD, 1)])
        self.assertEqual(self.store.read().delivery, {BRICK: 1})

    def test_unknown_start_cannot_be_replaced_by_a_fresh_order_scan(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
            state.uncertain[BOARD] = 1
        before = self.store.read()
        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.claim_home") as claim,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            self.assertRaisesRegex(ReviewRequired, "开工结果不明"),
        ):
            HomeOrderTask.run(self.task)
        claim.assert_not_called()
        board.assert_not_called()
        self.assertEqual(self.store.read(), before)

    def test_empty_board_replaces_previous_production_request_before_start(self):
        self.scan.return_value = Counter({BRICK: 69, STONE: 3})
        self.runner.fulfil_orders([Order(BRICK, 70)], kiln=False, followup=True)
        self.assertEqual(self.store.read().pending[0].remaining, 1)
        self.runner.fulfil_orders([], kiln=False, followup=True)
        self.runner.run()
        self.assertFalse(self.store.read().unsettled)
        self.assertFalse(self.started)

    def test_followup_reserves_full_accepted_cards_including_existing_stock(self):
        self.scan.return_value = Counter({BRICK: 69, STONE: 3})
        accepted = Order(BRICK, 70)
        self.runner.fulfil_orders([accepted, Order(BRICK, 900)], kiln=False, followup=True)
        state = self.store.read()
        self.assertEqual(state.delivery_orders, [accepted])
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(state.delivery, {BRICK: 70})
        self.assertEqual(state.pending[0].quantity, 1)

    def test_reopen_confirmed_wave_does_not_reissue(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        visit = self.runner.advance(threshold=0)
        self.assertGreater(visit.check_at, 0)
        self.assertEqual(len(self.store.read().slots), 1)
        self.scan.side_effect = [{}, {BOARD: 1}]
        again = self.runner.advance(should_yield=lambda: False)
        self.assertGreater(again.check_at, 0)
        self.assertEqual(again.remaining, 1)
        self.assertTrue(self.runner.advance(should_yield=lambda: False).progressed)
        self.assertFalse(self.store.read().unsettled)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_surplus_after_defer_pays_the_next_request_too(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        with self.store.edit() as state:
            state.request(BOARD, 2)
        self.scan.return_value = Counter({BOARD: 3})
        self.assertTrue(self.runner.advance(should_yield=lambda: False).progressed)
        state = self.store.read()
        self.assertFalse(state.unsettled or state.stale or state.next_check)
        self.assertEqual(state.stock, {BOARD: 3})
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_revisit_ignores_future_eta_and_all_slot_quantities_when_stock_is_sufficient(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 10})
            state.request(BOARD, 2)
            state.running[BOARD] = 380
            state.slots = [Slot("workbench", 0, BOARD, 900, state.updated, state.updated)]
            state.next_check = state.updated + 7200
        self.scan.return_value = {BOARD: 12}
        self.assertTrue(self.runner.advance(threshold=0, should_yield=lambda: True).progressed)
        self.nav.ensure_list.assert_not_called()
        self.task.sleep.assert_not_called()
        self.worker.enqueue.assert_not_called()
        self.claim.assert_called_once()
        self.scan.assert_called_once()
        self.assertFalse(self.store.read().unsettled)

    def test_parallel_outputs_are_credited_individually_before_the_next_visit(self):
        ingot, brick = 353005, 351001
        with self.store.edit() as state:
            state.snapshot({brick: 17})
            state.request(ingot, 380)
            state.request(brick, 73)
            state.running.update({ingot: 500, brick: 1})
            state.slots = [
                Slot("smeltery", 0, ingot, 500, state.updated, state.updated),
                Slot("smeltery", 1, brick, 1, state.updated, state.updated),
            ]
        self.scan.side_effect = [{ingot: 320, brick: 17}, {ingot: 380, brick: 35}, {ingot: 380, brick: 90}]
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 133)
        self.assertEqual([req.done for req in self.store.read().pending], [320, 0])
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 55)
        state = self.store.read()
        self.assertEqual(state.running, {brick: 55})
        self.assertEqual([(r.item, r.done) for r in state.pending], [(brick, 18)])
        self.assertTrue(self.runner.advance().progressed)
        self.worker.enqueue.assert_not_called()
        self.nav.ensure_list.assert_not_called()
        self.assertEqual(self.scan.call_count, 3)
        self.assertEqual(self.store.read().delta, {ingot: 380, brick: 73})
        self.assertFalse(self.store.read().unsettled)

    def test_interrupted_collection_restarts_at_the_backpack_before_submitting_reserved_orders(self):
        card = Order(BRICK, 2)
        with self.store.edit() as state:
            state.snapshot({STONE: 6})
            state.order({BRICK: 2}, kiln=False, followup=[card])
        self.runner.advance(threshold=0)
        self.scan.side_effect = [InputFocusError(), {BRICK: 1}, {BRICK: 2}]
        with self.assertRaises(InputFocusError):
            self.runner.refresh()
        interrupted = self.store.read()
        self.assertTrue(interrupted.stale and interrupted.slots)
        self.assertEqual(interrupted.running, {BRICK: 2})
        self.nav.ensure_list.reset_mock()

        def deliver(*, planned, on_delivery):
            self.assertEqual(self.scan.call_count, 3)
            self.assertEqual(planned, [card])
            on_delivery(card)
            return BoardScan([], 1)

        with (
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.side_effect = deliver
            HomeOrderTask.run(self.task)
        self.nav.ensure_list.assert_not_called()
        board.return_value.scan.assert_called_once()
        self.assertEqual(self.started, [(BRICK, 2)])
        self.assertFalse(self.store.read().unsettled)

    def test_alternative_building_cannot_clear_a_missing_workbench_after_a_partial_refresh(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12})
            state.request(BOARD, 2)
        visible = HomeBuilding.WORKBENCH
        self.nav.cards.side_effect = lambda b, frame: {(0, 0): Mock()} if b == visible else {}
        self.runner.advance(threshold=0)
        self.assertEqual(self.store.read().slots[0].building, "workbench")
        self.scan.return_value = {WOOD: 6, BOARD: 1}
        self.assertFalse(self.runner.refresh().slots)

        visible = HomeBuilding.WORKSHOP
        for _ in range(2):
            visit = self.runner.advance(should_yield=lambda: False)
            self.assertEqual(visit.remaining, 1)
            self.assertEqual(self.store.read().running, {BOARD: 1})
        self.assertEqual(self.started, [(BOARD, 2)])

        visible = HomeBuilding.WORKBENCH
        self.scan.side_effect = [{WOOD: 6, BOARD: 1}, {WOOD: 3, BOARD: 2}]
        self.assertTrue(self.runner.run())
        self.assertEqual(self.started, [(BOARD, 2), (BOARD, 1)])
        self.assertFalse(self.store.read().unsettled)

    def test_fewer_matching_buildings_block_replacement_but_not_receipt(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12})
            state.request(BOARD, 2)
        self.nav.cards.return_value = {(0, 0): Mock(), (1, 0): Mock()}
        self.runner.advance(threshold=0)
        self.nav.cards.return_value = {(1, 0): Mock()}
        self.scan.side_effect = [{WOOD: 6}, {WOOD: 6, BOARD: 2}]
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 2)
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(self.started, [(BOARD, 2)])
        self.assertFalse(self.store.read().unsettled)
        self.assertFalse(self.store.read().running_buildings)

    def test_legacy_wave_without_building_records_needs_all_possible_types_for_replacement(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12})
            state.request(BOARD, 2)
            state.running[BOARD] = 2
        self.scan.return_value = {WOOD: 6}
        self.nav.cards.side_effect = lambda b, frame: {(0, 0): Mock()} if b == HomeBuilding.WORKSHOP else {}
        self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 2)
        self.nav.cards.side_effect = None
        self.assertTrue(self.runner.advance().progressed)
        self.assertFalse(self.store.read().running)
        self.assertEqual(self.worker.idle.call_count, 2)

    def test_all_building_types_used_for_the_same_product_must_be_accounted_for(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 24})
            state.request(BOARD, 4)
        self.runner.advance(threshold=0)
        self.assertEqual({s.building for s in self.store.read().slots}, {"workbench", "workshop"})
        self.scan.return_value = {WOOD: 12}
        for visible in (HomeBuilding.WORKBENCH, HomeBuilding.WORKSHOP):
            self.nav.cards.side_effect = lambda b, frame: {(0, 0): Mock()} if b == visible else {}
            self.assertEqual(self.runner.advance(should_yield=lambda: False).remaining, 4)
        self.assertEqual(self.started, [(BOARD, 3), (BOARD, 1)])

    def test_busy_or_ambiguous_workbenches_block_replacement_but_not_receipt(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12})
            state.request(BOARD, 2)
        self.runner.advance(threshold=0)
        self.nav.cards.return_value = {(0, 0): Mock(), (1, 1): Mock()}
        self.worker.idle.side_effect = [True, False]
        self.scan.side_effect = [{BOARD: 1, WOOD: 6}, {BOARD: 2, WOOD: 6}]
        visit = self.runner.advance(should_yield=lambda: False)
        self.assertEqual(visit.remaining, 1)
        self.assertEqual(self.store.read().pending[0].done, 1)
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(self.worker.idle.call_count, 2)
        self.assertEqual(self.started, [(BOARD, 2)])
        self.assertFalse(self.store.read().unsettled)

    def test_idle_queues_allow_replacement_with_zero_and_negative_gains(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 2, BRICK: 1, WOOD: 12, STONE: 6})
            state.request(BOARD, 2)
            state.request(BRICK, 1)
        self.runner.advance(threshold=0)
        self.scan.side_effect = [{BOARD: 2, WOOD: 6, STONE: 3}, {BOARD: 4, BRICK: 2}]
        self.assertTrue(self.runner.run())
        self.assertCountEqual(self.started[2:], [(BOARD, 2), (BRICK, 1)])
        self.assertFalse(self.store.read().unsettled)

    def test_idle_workbench_only_replans_the_current_shortfall(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 12, BOARD: 2})
            state.request(BOARD, 3)
            state.running[BOARD] = 100
        self.worker.idle.return_value = True
        self.scan.side_effect = [{BOARD: 4, WOOD: 6}, {BOARD: 5, WOOD: 3}]
        self.assertTrue(self.runner.run())
        self.assertEqual(self.started, [(BOARD, 1)])
        self.assertFalse(self.store.read().unsettled)

    def test_queue_order_waits_only_for_an_actual_outstanding_request(self):
        with self.store.edit() as state:
            state.snapshot({})
            self.assertTrue(state.queue_order("x", BOARD, 1))
            self.assertFalse(state.queue_order("x", BOARD, 1))
            state.snapshot({BOARD: 1})
        with self.store.edit() as state:
            self.assertFalse(state.pending)
            self.assertTrue(state.queue_order("x", BOARD, 1))

    def test_empty_board_never_opens_inventory(self):
        with (
            patch("src.tasks.onetime.home_order_task.claim_home"),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
        ):
            board.return_value.scan.return_value = BoardScan([], 0)
            HomeOrderTask.run(self.task)
        self.scan.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_kiln_rechecks_actual_currency_before_consuming_anything(self):
        self.scan.return_value = Counter({303004: 9, 350006: 1})
        self.worker.particle_stock.return_value = 2
        self.assertEqual(self.runner.fulfil_orders([Order(353005, 1)], kiln=True), 0)
        self.worker.particle_stock.assert_called_once_with(ITEM_RECIPES[303007], 3)
        self.worker.enqueue.assert_not_called()
        self.claim.assert_not_called()

    def test_no_available_slots_do_not_trigger_another_scan(self):
        with self.store.edit() as state:
            state.snapshot({STONE: 3})
            state.request(BRICK, 1)
        self.worker.enqueue.side_effect = None
        self.worker.enqueue.return_value = None
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.scan.assert_not_called()
        self.assertEqual(self.store.read().pending[0].remaining, 1)

    def test_pure_equipment_run_skips_regular_scan_tracks_progress_and_removes_completed(self):
        with self.store.edit() as state:
            state.equip_requests.append(
                EquipRequest(item=CLOUD_RING, quantity=2, baseline=15, done=0, current=15, checked=True)
            )
            state.request_equipment(SWORD, 3)

        def fake_forge_run(
            _forge_self: ForgeRunner,
            target_equip: EquipmentTarget,
            _target_count: int = 0,
            *,
            additional: int | None = None,
            baseline: int | None = None,
            done: int = 0,
            on_progress: object = None,
        ) -> ForgeRunResult:
            assert callable(on_progress)
            # Neither completed nor first-attempt equipment forges scan the ordinary backpack beforehand.
            self.scan.assert_not_called()
            self.claim.assert_not_called()
            cand = target_equip.candidates[0]
            if target_equip.item.item_id == CLOUD_RING:
                self.assertEqual((additional, baseline, done), (2, 15, 0))
                res = ForgeRunResult(
                    equipment=target_equip,
                    target=17,
                    current_count=17,
                    checked=True,
                    baseline=15,
                    done=2,
                    active_recipe_key=cand.recipe_key,
                    active_recipe=cand.recipe,
                    status=ForgeStatus.COMPLETED,
                )
                on_progress(res)
                return res
            self.assertEqual((target_equip.item.item_id, additional, baseline, done), (SWORD, 3, None, 0))
            mid = ForgeRunResult(
                equipment=target_equip,
                target=5,
                current_count=2,
                checked=True,
                baseline=2,
                done=0,
                started=4,
                in_flight=4,
                active_recipe_key=cand.recipe_key,
                active_recipe=cand.recipe,
                status=ForgeStatus.IN_PROGRESS,
            )
            on_progress(mid)
            mid_state = self.store.read()
            self.assertEqual(mid_state.equip_requests[0].in_flight, 4)
            self.assertEqual(mid_state.equip_requests[0].baseline, 2)
            out = ForgeRunResult(
                equipment=target_equip,
                target=5,
                current_count=3,
                checked=True,
                baseline=2,
                done=1,
                started=4,
                in_flight=0,
                active_recipe_key=cand.recipe_key,
                active_recipe=cand.recipe,
                status=ForgeStatus.OUT_OF_MATERIALS,
            )
            on_progress(out)
            return out

        with patch.object(ForgeRunner, "run", autospec=True, side_effect=fake_forge_run):
            self.runner.run()

        # Only SWORD's OUT_OF_MATERIALS triggers a single on-demand refresh to check raw materials.
        self.assertEqual(self.scan.call_count, 1)
        self.assertEqual(self.claim.call_count, 1)
        after = self.store.read()
        self.assertEqual(after.equip_stock, {CLOUD_RING: 17, SWORD: 3})
        self.assertEqual(len(after.equip_requests), 1)
        remaining_req = after.equip_requests[0]
        self.assertEqual(
            (
                remaining_req.item,
                remaining_req.quantity,
                remaining_req.done,
                remaining_req.baseline,
                remaining_req.in_flight,
                remaining_req.status,
            ),
            (SWORD, 3, 1, 2, 0, ForgeStatus.OUT_OF_MATERIALS.value),
        )

    def test_mixed_queue_runs_equipment_even_when_regular_item_is_blocked(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 0})
            state.request(BOARD, 2)
            state.request_equipment(GOLD_BLADE, 1)

        target_blade = EQUIPMENT_TARGETS_BY_ID[GOLD_BLADE]
        cand = target_blade.candidates[0]
        done_res = ForgeRunResult(
            equipment=target_blade,
            target=1,
            current_count=1,
            checked=True,
            baseline=0,
            done=1,
            started=2,
            active_recipe_key=cand.recipe_key,
            active_recipe=cand.recipe,
            status=ForgeStatus.COMPLETED,
        )
        with patch.object(ForgeRunner, "run", return_value=done_res) as forge_mock:
            self.runner.run()

        forge_mock.assert_called_once()
        after = self.store.read()
        self.assertEqual(len(after.pending), 1)
        self.assertEqual(after.equip_requests, [])
        self.assertEqual(after.equip_stock[GOLD_BLADE], 1)

    def test_equipment_run_auto_crafts_intermediates_before_forge_and_after_locked_candidate(self):
        def started_totals() -> Counter[int]:
            totals: Counter[int] = Counter()
            for item_id, qty in self.started:
                totals[item_id] += qty
            return totals

        # 1. Fresh stock has raw materials for 云棉布(313011) and 镜铁锭(353002), 0 crafted intermediates.
        with self.store.edit() as state:
            state.snapshot({305902: 15, 303004: 15, 350006: 5, 702: 200, 353007: 16, 353012: 8})
            state.request_equipment(CLOUD_RING, 1)

        self.scan.return_value = {313011: 5, 353002: 5, 702: 200, 353007: 16, 353012: 8}
        target_ring = EQUIPMENT_TARGETS_BY_ID[CLOUD_RING]
        cand0 = target_ring.candidates[0]
        done_res = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=1,
            checked=True,
            baseline=0,
            done=1,
            started=1,
            active_recipe_key=cand0.recipe_key,
            active_recipe=cand0.recipe,
            status=ForgeStatus.COMPLETED,
        )
        with patch.object(ForgeRunner, "run", return_value=done_res) as forge_mock:
            self.assertTrue(self.runner.run())
        self.assertEqual(started_totals(), Counter({313011: 5, 353002: 5}))
        forge_mock.assert_called_once()
        after = self.store.read()
        self.assertEqual(after.requests, [])
        self.assertEqual(after.equip_requests, [])

        # 2. Candidate 0 is locked -> ForgeRunner reports locked_recipes & OUT_OF_MATERIALS ->
        # runner skips locked candidate 0, refreshes stock, crafts candidate 1's 精鞣皮革(313002), and retries forge.
        self.started.clear()
        cand1 = target_ring.candidates[1]
        with self.store.edit() as state:
            # Candidate 0 is ready in stock, candidate 1 lacks 精鞣皮革(313002) but has raw 完整的兽皮(302002).
            state.snapshot({313011: 5, 353002: 5, 302002: 15, 702: 400, 353007: 24, 353012: 12, 303018: 12})
            state.request_equipment(CLOUD_RING, 1)
        self.scan.side_effect = [
            {313011: 5, 353002: 5, 302002: 15, 702: 400, 353007: 24, 353012: 12, 303018: 12},
            {313011: 5, 353002: 5, 313002: 5, 702: 400, 353007: 24, 353012: 12, 303018: 12},
        ]
        out_locked = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=0,
            checked=True,
            baseline=0,
            done=0,
            active_recipe_key=cand1.recipe_key,
            active_recipe=cand1.recipe,
            status=ForgeStatus.OUT_OF_MATERIALS,
            locked_recipes=(cand0.recipe_key,),
        )
        done_cand1 = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=1,
            checked=True,
            baseline=0,
            done=1,
            started=1,
            active_recipe_key=cand1.recipe_key,
            active_recipe=cand1.recipe,
            status=ForgeStatus.COMPLETED,
        )
        with patch.object(ForgeRunner, "run", side_effect=[out_locked, done_cand1]) as forge_mock:
            self.assertTrue(self.runner.run())
        self.assertEqual(started_totals(), Counter({313002: 5}))
        self.assertEqual(forge_mock.call_count, 2)
        self.assertEqual(self.store.read().equip_requests, [])
        self.assertEqual(self.store.read().requests, [])

        # 3. Competing equipment requests sharing raw ore do not deadlock each other at runtime.
        self.started.clear()
        with self.store.edit() as state:
            # Enough raw materials for 1 CLOUD_RING only; queue CLOUD_RING and another piece sharing 云棉(305902).
            state.snapshot({305902: 15, 303004: 15, 350006: 5, 702: 200, 353007: 16, 353012: 8})
            state.request_equipment(CLOUD_RING, 1)
            state.request_equipment(50137, 1)
        self.scan.side_effect = None
        self.scan.return_value = {313011: 5, 353002: 5, 702: 200, 353007: 16, 353012: 8}
        target_wind = EQUIPMENT_TARGETS_BY_ID[50137]
        wind_out = ForgeRunResult(
            equipment=target_wind,
            target=1,
            current_count=0,
            checked=True,
            baseline=0,
            done=0,
            status=ForgeStatus.OUT_OF_MATERIALS,
        )
        with patch.object(ForgeRunner, "run", side_effect=[done_res, wind_out]):
            self.assertTrue(self.runner.run())
        self.assertEqual(started_totals(), Counter({313011: 5, 353002: 5}))
        self.assertEqual([r.item for r in self.store.read().equip_requests], [50137])

    def test_equipment_prep_handles_unscanned_refresh_locked_reprep_resumed_progress_and_orphans(self):
        def started_totals() -> Counter[int]:
            totals: Counter[int] = Counter()
            for item_id, qty in self.started:
                totals[item_id] += qty
            return totals

        target_ring = EQUIPMENT_TARGETS_BY_ID[CLOUD_RING]
        cand0, cand1 = target_ring.candidates[0], target_ring.candidates[1]
        done_res = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=1,
            checked=True,
            baseline=0,
            done=1,
            started=1,
            active_recipe_key=cand0.recipe_key,
            active_recipe=cand0.recipe,
            status=ForgeStatus.COMPLETED,
        )

        # 1. Pure equipment order on an unscanned ledger (updated == 0): after OUT_OF_MATERIALS,
        # refresh once on demand, craft missing intermediates, and complete forge.
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 1)
        out_first = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=0,
            checked=True,
            baseline=0,
            done=0,
            active_recipe_key=cand0.recipe_key,
            active_recipe=cand0.recipe,
            status=ForgeStatus.OUT_OF_MATERIALS,
        )
        self.scan.side_effect = [
            {305902: 15, 303004: 15, 350006: 5, 702: 200, 353007: 16, 353012: 8},
            {313011: 5, 353002: 5, 702: 200, 353007: 16, 353012: 8},
        ]
        with patch.object(ForgeRunner, "run", side_effect=[out_first, done_res]) as forge_mock:
            self.assertTrue(self.runner.run())
        self.assertEqual(started_totals(), Counter({313011: 5, 353002: 5}))
        self.assertEqual(forge_mock.call_count, 2)
        self.assertEqual(self.store.read().equip_requests, [])

        # 2. Pre-prep crafted cand0's inputs, then cand0 turned out locked -> narrowed candidate set
        # must re-allow prep for cand1's 精鞣皮革(313002).
        self.started.clear()
        with self.store.edit() as state:
            state.snapshot(
                {305902: 15, 303004: 15, 350006: 5, 302002: 15, 702: 400, 353007: 24, 353012: 12, 303018: 12}
            )
            state.request_equipment(CLOUD_RING, 1)
        self.scan.side_effect = [
            {313011: 5, 353002: 5, 302002: 15, 702: 400, 353007: 24, 353012: 12, 303018: 12},
            {313011: 5, 353002: 5, 302002: 15, 702: 400, 353007: 24, 353012: 12, 303018: 12},
            {313011: 5, 353002: 5, 313002: 5, 702: 400, 353007: 24, 353012: 12, 303018: 12},
        ]
        out_locked = ForgeRunResult(
            equipment=target_ring,
            target=1,
            current_count=0,
            checked=True,
            baseline=0,
            done=0,
            active_recipe_key=cand1.recipe_key,
            active_recipe=cand1.recipe,
            status=ForgeStatus.OUT_OF_MATERIALS,
            locked_recipes=(cand0.recipe_key,),
        )
        done_cand1 = replace(done_res, active_recipe_key=cand1.recipe_key, active_recipe=cand1.recipe)
        with patch.object(ForgeRunner, "run", side_effect=[out_locked, done_cand1]) as forge_mock:
            self.assertTrue(self.runner.run())
        self.assertEqual(started_totals(), Counter({313011: 5, 353002: 5, 313002: 5}))
        self.assertEqual(forge_mock.call_count, 2)
        self.assertEqual(self.store.read().equip_requests, [])

        # 3. Resumed equipment request (baseline already set) checks equipment progress before prepping,
        # so an already-satisfied request does not wastefully craft intermediates.
        self.started.clear()
        with self.store.edit() as state:
            state.snapshot({305902: 15, 303004: 15, 350006: 5, 702: 200, 353007: 16, 353012: 8})
            state.equip_requests.append(
                EquipRequest(item=CLOUD_RING, quantity=16, done=15, baseline=0, current=15, checked=True)
            )
        already_done = ForgeRunResult(
            equipment=target_ring,
            target=16,
            current_count=16,
            checked=True,
            baseline=0,
            done=16,
            active_recipe_key=cand0.recipe_key,
            active_recipe=cand0.recipe,
            status=ForgeStatus.COMPLETED,
        )
        with patch.object(ForgeRunner, "run", return_value=already_done) as forge_mock:
            self.assertTrue(self.runner.run())
        self.assertEqual(self.started, [])
        forge_mock.assert_called_once()
        self.assertEqual(self.store.read().equip_requests, [])

        # 4. Leftover source="equip" requests are reconciled when active, then cleared by non-equipment
        # advance() so they neither trigger unauthorized new batches nor orphan-block future prep.
        self.started.clear()
        with self.store.edit() as state:
            state.snapshot({305902: 30, 313011: 0})
            state.request(313011, 5, source="equip", kiln=False)
            state.requests[-1].owner = f"equip:{CLOUD_RING}"
            state.running[313011] = 2
            state.running_buildings[313011] = {TERMINAL_RECIPES[313011].buildings[0].value: 1}
        self.scan.side_effect = None
        self.scan.return_value = {305902: 24, 313011: 2}
        self.worker.idle.return_value = True
        visit = self.runner.advance()
        self.assertTrue(visit.progressed)
        self.assertEqual(self.store.read().requests, [])
        self.assertEqual(self.store.read().running, {})
        # Follow-up non-equipment advance() must not spawn new batches for the dropped equip prep.
        self.runner.advance()
        self.assertEqual(self.started, [])


class TerminalGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-test", "-platform", "offscreen"])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        with self.store.edit() as state:
            state.snapshot({WOOD: 60})
        self.tab = HomeTerminalTab(self.store)
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.tab.resize(860, 630)
        self.tab.show()
        self.addCleanup(self.close_tab)
        self.app.processEvents()

    def close_tab(self):
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def inventory_task(self):
        # Keep the real task-page launch and cancellation paths, without starting the game.
        with patch("ok.core.start_controller.Handler"):
            controller = StartController({}, Event())
        app = SimpleNamespace(tr=str, start_controller=controller)
        executor = Mock(current_task=None, current_job=None, exclusive_owner=None, pause_start=None, paused=False)
        executor.trigger_tasks = []
        executor.waiting_for_task.return_value = None
        task = HomeInventoryTask(executor, app)
        executor.onetime_tasks = [task, HomeProductionTask(executor, app)]
        executor.get_task_by_class.side_effect = {type(t): t for t in executor.onetime_tasks}.__getitem__
        self.executor = executor
        self.tab.executor = executor
        self.enterContext(patch.object(og, "app", app))
        self.enterContext(patch.object(og, "executor", executor))
        self.enterContext(patch.object(terminal_store, "path", self.store.path))
        return task, controller

    def queue_pending_task(self, controller):
        # A running trigger lets the controller enqueue without accessing a real device.
        self.executor.current_task = object()
        controller.handler.post.call_args.args[0]()

    def test_update_button_queues_registered_task_once_and_stops_pending_launch(self):
        task, controller = self.inventory_task()
        self.assertIn([HomeInventoryTask.__module__, HomeInventoryTask.__name__], config["onetime_tasks"])
        self.assertIn(task, visible_tasks(self.tab.executor)[0])
        self.assertEqual(task.name, self.tab.refresh.text())
        self.executor.device_manager.capture_method = None
        self.tab.refresh.click()
        self.tab._launch(True)
        self.tab._tick()
        self.assertTrue(controller.is_task_pending(task))
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        self.assertTrue(self.tab.stop.isVisible())
        self.assertFalse(self.tab.refresh.isVisible())
        controller.handler.post.assert_called_once()
        self.executor.submit.assert_not_called()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(task))
        self.assertIsNone(task.requested_store)
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.tab.stop.isVisible())

    def test_terminal_refresh_overrides_the_switch_for_one_launch_only(self):
        task, controller = self.inventory_task()
        original = task.config = {"自动开始制作": True}
        self.tab.refresh.click()
        self.queue_pending_task(controller)
        seen = []

        def refresh():
            seen.append(task.config["自动开始制作"])
            return TerminalState()

        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner") as make_runner:
            runner = make_runner.return_value
            runner.refresh.side_effect = refresh
            task.run()
            make_runner.assert_called_once_with(task, self.store)
            runner.run.assert_not_called()
            self.assertIs(task.config, original)
            task.run()
            runner.run.assert_called_once_with()
        self.assertEqual(seen, [False, True])
        self.assertEqual(original, {"自动开始制作": True})
        task.disable()

    def test_daily_does_not_consume_a_pending_terminal_refresh(self):
        task, controller = self.inventory_task()
        daily = DailyTask(self.executor, SimpleNamespace(tr=str))
        self.tab.refresh.click()
        self.assertTrue(controller.is_task_pending(task))
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner") as make_runner:
            make_runner.return_value.refresh.return_value = TerminalState()
            daily.home_inventory.run()
            make_runner.return_value.run.assert_called_once_with()
            self.assertEqual(task.completed_runs, 0)
            self.assertIs(task.requested_store, self.store)
            self.queue_pending_task(controller)
            task.run()
            self.assertEqual(task.completed_runs, 1)
            self.assertEqual(make_runner.return_value.refresh.call_count, 2)
            self.assertEqual(make_runner.return_value.run.call_count, 1)
        task.disable()

    def test_task_page_update_is_visible_and_stoppable_in_terminal(self):
        task, controller = self.inventory_task()
        controller.start(task)
        self.queue_pending_task(controller)
        self.assertTrue(task.enabled)
        self.tab._tick()
        self.assertTrue(self.tab.stop.isVisible())
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        task.running = True
        self.tab._tick()
        self.assertEqual(self.tab.message.text(), "正在收集并扫描背包…")
        self.tab.stop.click()
        self.assertFalse(task.enabled)
        task.running = False
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())

    def test_automatic_inventory_crafting_protects_equipment_edits_until_stopped(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 1)
        controller.start(task)
        self.queue_pending_task(controller)
        task.running = True

        def forge():
            self.tab._tick()
            self.assertEqual(self.tab.message.text(), "正在盘点并锻造目标装备…")
            with patch.object(Dialog, "exec") as show:
                self.tab._equip_dialog(CLOUD_RING)
            show.assert_not_called()
            raise HomeReadError("stopped")

        with (
            patch("src.home.scheduler.claim_home"),
            patch("src.home.scheduler.HomeInventory.scan", return_value={}),
            patch.object(TerminalRunner, "_run_equipment", side_effect=forge),
            self.assertRaisesRegex(HomeReadError, "stopped"),
        ):
            task.run()
        self.assertFalse(task.crafting)
        self.assertEqual(task.completed_runs, 0)
        task.running = False
        task.disable()
        self.tab._tick()
        self.assertFalse(self.tab._equipment_busy())

    def test_continue_uses_existing_stock_without_forcing_a_scan(self):
        _, controller = self.inventory_task()
        production = self.executor.onetime_tasks[1]
        with (
            patch.object(production, "ensure_main") as ensure,
            patch("src.home.scheduler.claim_home") as collect,
        ):
            self.tab._launch(False)
            self.assertTrue(controller.is_task_pending(production))
            production.run()
            ensure.assert_called_once()
            collect.assert_not_called()
            with self.assertRaises(ValueError):
                production.run()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(production))
        self.executor.submit.assert_not_called()

    def test_registered_editor_grid_and_pinyin(self):
        self.assertIn(["src.gui.home_terminal_tab", "HomeTerminalTab"], config["custom_tabs"])
        self.assertIn("HomeProductionTask", [task[1] for task in config["onetime_tasks"]])
        self.assertEqual(self.tab.tabs.keys(), ["inventory", "equipment", "details", "rules"])
        self.assertEqual(
            [self.tab.tabs.item(k).text() for k in ("inventory", "equipment", "details", "rules")],
            ["道具", "装备", "制作详情", "请求管理"],
        )
        self.assertEqual(self.tab.refresh.variant, "secondary")
        self.assertEqual(self.tab.continue_button.variant, "primary")
        self.assertIs(self.tab.refresh.parentWidget(), self.tab.tabs)
        self.assertIs(self.tab.continue_button.parentWidget(), self.tab.tabs)
        self.assertIs(self.tab.stop.parentWidget(), self.tab.tabs)
        self.assertLess(self.tab.refresh.geometry().right(), self.tab.continue_button.geometry().left())
        self.assertLess(self.tab.tabs.geometry().bottom(), self.tab.search.mapTo(self.tab.view, QPoint(0, 0)).y())
        self.assertEqual(self.tab.names[MEATBALLS], "普通星临者素肉丸")
        self.assertEqual(self.tab._item_name(MEATBALLS), "普通星临者素肉丸  1★")
        self.assertEqual(self.tab.names[BOARD], "软木板")
        # Non-CJK locales without full prefixed entries fall back cleanly to the translated base name.
        en_widget = SimpleNamespace(tr=lambda s: {"派派粉": "Pie Flour"}.get(s, s))
        self.assertEqual(backpack_item_name(en_widget, 1400601), "Pie Flour")
        self.assertEqual(format_graded_name(backpack_item_name(en_widget, 1400601), 1), "Pie Flour  1★")
        jp_widget = SimpleNamespace(
            tr=lambda s: {"普通派派粉": "普通のペペパウダー", "派派粉": "ペペパウダー"}.get(s, s)
        )
        self.assertEqual(backpack_item_name(jp_widget, 1400601), "普通のペペパウダー")
        grid = self.tab.grid
        self.assertEqual(grid.filter_items("★", True), 0)
        grid.filter_items("", True)
        self.assertEqual(grid.count(), len(BACKPACK_ITEMS) + len(FOOD_PRIORITIES))
        self.assertGreaterEqual(grid.visualRect(grid.model().index(0, 0)).height(), 100)
        self.tab.search.setText("ruanmub")
        found = set(grid.visible_keys())
        self.assertIn(BOARD, found)
        self.assertNotIn(WOOD, found)

    def test_priority_entries_are_searchable_craftable_and_have_no_fake_stock(self):
        grid = self.tab.grid
        self.assertIn("优先高品质食材", self.tab.names[HIGH])
        self.assertIn("优先低品质食材", self.tab.names[LOW])
        self.assertEqual(grid.filter_items("星临者素肉丸", True, 1), 7)
        index = grid.index_for_key(HIGH)
        self.assertTrue(index.isValid())
        self.assertNotIn("★", index.data())
        self.assertEqual(grid.filter_items("星临者素肉丸", True, 2), 0)
        with patch.object(self.tab, "_choose_quantity") as choose:
            self.tab._choose(HIGH)
        choose.assert_called_once_with(HIGH, 1, False)
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 1, 9004204: 2})
            state.request(HIGH, 1)
            state.rules[HIGH] = Rule(4, 1)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertEqual(self.tab.details.item(0, 1).text(), "3")
        self.tab.tabs.set_current("rules")
        self.assertEqual(self.tab.rules.item(0, 1).text(), "3")

    def test_terminal_preserves_tab_and_text_cursors(self):
        for key in ("inventory", "equipment", "details", "rules"):
            self.assertEqual(self.tab.tabs.item(key).cursor().shape(), Qt.CursorShape.PointingHandCursor)
        for widget in (
            self.tab.grid,
            self.tab.grid.viewport(),
            self.tab.equip_grid,
            self.tab.equip_grid.viewport(),
            self.tab.item_category,
            self.tab.item_building,
            self.tab.item_rarity,
            self.tab.equip_group,
            self.tab.equip_slot,
            self.tab.equip_rarity,
            self.tab.refresh,
        ):
            self.assertEqual(widget.cursor().shape(), Qt.CursorShape.ArrowCursor)
        self.assertEqual(self.tab.search.cursor().shape(), Qt.CursorShape.IBeamCursor)

    def test_only_unfinished_requests_remain_in_details(self):
        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.request(BOARD, 2)
            state.request(BOARD, 3)
            state.snapshot({BOARD: 3})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 1)
        self.assertEqual(self.tab.history.item(0, 2).text(), "1 / 3")
        with self.store.edit() as state:
            state.snapshot({BOARD: 5})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 0)
        self.assertFalse(self.tab.continue_button.isEnabled())

    def test_confirmed_batch_can_continue_without_a_slot_or_an_inventory_prompt(self):
        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.running[BOARD] = 2
        self.tab._tick()
        self.assertTrue(self.tab.continue_button.isEnabled())
        self.assertEqual(self.tab.continue_button.text(), "继续生产")
        self.assertIn("净增量", self.tab.caption.text())
        with self.store.edit() as state:
            state.running.clear()
            state.request(BOARD, 2)
            state.uncertain[BOARD] = 2
        self.tab._tick()
        self.assertFalse(self.tab.continue_button.isEnabled())
        self.assertIn("开工结果不明", self.tab.caption.text())

    def test_partial_delivery_shows_the_remaining_reservation_even_without_crafting_requests(self):
        card = Order(BOARD, 3)
        with self.store.edit() as state:
            state.snapshot({BOARD: 6})
            state.order({BOARD: 6}, kiln=False, followup=[card, card])
            state.confirm_delivery(card)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 1)
        self.assertEqual(self.tab.details.item(0, 4).text(), "订单预留 3")
        self.assertIn("未全部确认交付", self.tab.caption.text())

    def test_single_page_confirmation_and_cancel(self):
        self.assertTrue(self.tab.grid.index_for_key(BOARD).isValid())
        opened = []

        def choose(dialog: Dialog) -> bool:
            opened.append(dialog.title_label.text())
            self.assertFalse(self.store.read().requests)
            self.assertEqual(dialog.ok_button.text(), "确认")
            self.assertEqual(dialog.cancel_button.text(), "取消")
            box = dialog.findChild(NumberBox)
            assert box is not None
            box_layout = box.layout()
            assert box_layout is not None
            box_layout.activate()
            self.assertEqual(box.minus_button.text(), "MIN")
            self.assertEqual(box.plus_button.text(), "MAX")
            self.assertGreaterEqual(box.minus_button.width(), box.minus_button.sizeHint().width())
            self.assertGreaterEqual(box.plus_button.width(), box.plus_button.sizeHint().width())
            self.assertEqual(box.minus_button.width(), box.plus_button.width())
            self.assertTrue(box.plus_button.isEnabled())
            table = dialog.findChild(Table)
            assert table is not None
            self.assertGreaterEqual(table.rowCount(), 2)
            first_cell = table.item(0, 0)
            assert first_cell is not None
            self.assertFalse(first_cell.icon().isNull())
            next(button for button in dialog.findChildren(Button) if button.text() == "+10").click()
            self.assertEqual(box.value(), 11)
            wood_row = next(
                r for r in range(table.rowCount()) if (cell := table.item(r, 0)) is not None and cell.data(KEY) == WOOD
            )
            used_cell = table.item(wood_row, 1)
            assert used_cell is not None
            self.assertEqual(used_cell.text(), "33")
            return True

        with (
            patch.object(Dialog, "exec", autospec=True, return_value=False),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(BOARD)
            self.assertFalse(self.store.read().requests)
            launch.assert_not_called()
        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=choose),
            patch.object(self.tab, "_ready", return_value=True),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(BOARD)
            self.assertEqual(opened, ["道具制作"])
            self.assertEqual(self.store.read().pending[0].quantity, 11)
            launch.assert_not_called()
            # Stay on the current tab without jumping to details.
            self.assertEqual(self.tab.tabs.current_key(), "inventory")
            self.tab.tabs.set_current("details")
            self.assertEqual(self.tab.history.rowCount(), 1)

    def test_missing_inputs_and_stale_stock_allow_direct_confirmation(self):
        def accept_missing(dialog: Dialog) -> bool:
            self.assertTrue(dialog.ok_button.isEnabled())
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertFalse(box.plus_button.isEnabled())
            table = dialog.findChild(Table)
            assert table is not None
            stone_row = next(
                r for r in range(table.rowCount()) if (cell := table.item(r, 0)) is not None and cell.data(KEY) == STONE
            )
            missing_cell = table.item(stone_row, 3)
            assert missing_cell is not None
            self.assertEqual(missing_cell.text(), "3")
            return True

        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=accept_missing),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(BRICK)
            launch.assert_not_called()
        self.assertEqual([(r.item, r.quantity) for r in self.store.read().pending], [(BRICK, 1)])

        # Stale inventory also submits directly without launching a scan, and marks awaiting_baseline.
        with self.store.edit() as state:
            state.stale = True
        self.tab._tick()
        with (
            patch.object(Dialog, "exec", autospec=True, return_value=True),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose_quantity(BOARD, 6, True)
            launch.assert_not_called()
        pending = self.store.read().pending
        self.assertEqual(
            [(r.item, r.quantity, r.kiln, r.awaiting_baseline) for r in pending[-1:]], [(BOARD, 6, True, True)]
        )

    def test_open_dialog_refreshes_max_and_table_when_stock_changes(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 6})
        self.tab._tick(force=True)

        def inspect_live(dialog: Dialog) -> bool:
            box = dialog.findChild(NumberBox)
            table = dialog.findChild(Table)
            assert box is not None and table is not None
            box.plus_button.click()
            self.assertEqual(box.value(), 2)

            # 1. Background tick while dialog is open updates MAX and recipe table live.
            with self.store.edit() as state:
                state.snapshot({WOOD: 15})
            self.tab._tick()
            self.assertTrue(box.plus_button.isEnabled())
            box.plus_button.click()
            self.assertEqual(box.value(), 5)
            wood_row = next(
                r for r in range(table.rowCount()) if (cell := table.item(r, 0)) is not None and cell.data(KEY) == WOOD
            )
            used_cell = table.item(wood_row, 1)
            assert used_cell is not None
            self.assertEqual(used_cell.text(), "15")

            # 2. Clicking MAX even before the next timer tick pulls latest store stock.
            with self.store.edit() as state:
                state.snapshot({WOOD: 21})
            box.minus_button.click()
            self.assertEqual(box.value(), 1)
            box.plus_button.click()
            self.assertEqual(box.value(), 7)
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=inspect_live):
            self.tab._choose(BOARD)
        # Background inventory grid and dirty flags reflect the stock synced by MAX even after Cancel.
        wood_tip = self.tab.grid.index_for_key(WOOD).data(Qt.ItemDataRole.ToolTipRole)
        self.assertIsInstance(wood_tip, str)
        self.assertIn("21", wood_tip)
        self.assertTrue(self.tab._dirty["details"])
        self.tab._tick()
        self.assertIn("21", self.tab.grid.index_for_key(WOOD).data(Qt.ItemDataRole.ToolTipRole))

    def test_add_edit_disable_and_delete_rule(self):
        def create(dialog):
            dialog.findChild(QLineEdit).setText("ruanmub")
            fields = dialog.findChildren(NumberBox)
            fields[0].setValue(4)
            fields[1].setValue(32)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=create):
            self.tab._rule_dialog()
        self.assertEqual(self.store.read().rules, {BOARD: Rule(4, 32)})

        def disable(dialog):
            from PySide6.QtWidgets import QCheckBox

            dialog.findChildren(QCheckBox)[0].setChecked(False)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=disable):
            self.tab._rule_dialog(BOARD)
        self.assertFalse(self.store.read().rules[BOARD].enabled)

        def delete(dialog):
            dialog.choice = "delete"
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=delete):
            self.tab._rule_dialog(BOARD)
        self.assertEqual(self.store.read().rules, {})

    def test_inventory_category_and_building_filters(self):
        self.assertFalse(hasattr(self.tab, "mode"))
        self.assertEqual(
            [self.tab.item_category.itemText(i) for i in range(self.tab.item_category.count())],
            ["全部分类", "收藏品", "养成材料", "素材", "药剂", "料理"],
        )
        self.assertEqual(self.tab.item_building.count(), 1 + len(TERMINAL_BUILDINGS))
        self.assertEqual(
            [self.tab.item_rarity.itemText(i) for i in range(self.tab.item_rarity.count())],
            ["全部稀有度", "白色", "绿色", "蓝色", "紫色", "金色"],
        )
        self.assertLess(self.tab.item_category.geometry().right(), self.tab.item_building.geometry().left())
        self.assertLess(self.tab.item_building.geometry().right(), self.tab.item_rarity.geometry().left())
        material_idx = self.tab.item_category.findText("素材")
        self.tab.item_category.setCurrentIndex(material_idx)
        materials = set(self.tab.grid.visible_keys())
        self.assertIn(WOOD, materials)
        self.assertIn(BOARD, materials)
        self.assertNotIn(MEATBALLS, materials)
        self.assertNotIn(HIGH, materials)

        dish_idx = self.tab.item_category.findText("料理")
        self.tab.item_category.setCurrentIndex(dish_idx)
        dishes = set(self.tab.grid.visible_keys())
        self.assertIn(MEATBALLS, dishes)
        self.assertIn(HIGH, dishes)
        self.assertNotIn(WOOD, dishes)
        self.assertNotIn(BOARD, dishes)

        self.tab.item_category.setCurrentIndex(0)
        bench_idx = self.tab.item_building.findText("工作台")
        self.tab.item_building.setCurrentIndex(bench_idx)
        bench_items = set(self.tab.grid.visible_keys())
        self.assertIn(BOARD, bench_items)
        self.assertNotIn(WOOD, bench_items)
        self.assertNotIn(MEATBALLS, bench_items)

        self.tab.item_building.setCurrentIndex(0)
        white_idx = self.tab.item_rarity.findData(0)
        self.tab.item_rarity.setCurrentIndex(white_idx)
        white_items = set(self.tab.grid.visible_keys())
        self.assertIn(WOOD, white_items)
        self.assertTrue(all(BACKPACK_ITEMS[output_ids(k)[0]].rarity == 0 for k in white_items))
        gold_idx = self.tab.item_rarity.findData(4)
        self.tab.item_rarity.setCurrentIndex(gold_idx)
        gold_items = set(self.tab.grid.visible_keys())
        self.assertNotIn(WOOD, gold_items)
        self.assertTrue(gold_items and all(BACKPACK_ITEMS[output_ids(k)[0]].rarity == 4 for k in gold_items))

    def test_equipment_tab_filters_and_pinyin(self):
        self.tab.tabs.set_current("equipment")
        self.app.processEvents()
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.tab.item_category.isVisible())
        self.assertFalse(self.tab.item_building.isVisible())
        self.assertFalse(self.tab.item_rarity.isVisible())
        self.assertTrue(self.tab.search.isVisible())
        self.assertTrue(self.tab.equip_group.isVisible())
        self.assertTrue(self.tab.equip_slot.isVisible())
        self.assertTrue(self.tab.equip_rarity.isVisible())
        self.assertLess(self.tab.equip_group.geometry().right(), self.tab.equip_slot.geometry().left())
        self.assertLess(self.tab.equip_slot.geometry().right(), self.tab.equip_rarity.geometry().left())
        self.assertIn("装备", self.tab.search.placeholderText())

        egrid = self.tab.equip_grid
        self.assertEqual(egrid.count(), 132)
        self.assertFalse(item_icon(CLOUD_RING).isNull())

        # Independent filters (no slot -> set reset): select "陷阵勇志", switch slot to "手饰" (5) then "武器" (1)
        all_group_count = self.tab.equip_group.count()
        valor_idx = next(
            i for i in range(self.tab.equip_group.count()) if self.tab.equip_group.itemData(i) == "陷阵勇志"
        )
        self.tab.equip_group.setCurrentIndex(valor_idx)
        hand_idx = next(i for i in range(self.tab.equip_slot.count()) if self.tab.equip_slot.itemData(i) == 5)
        self.tab.equip_slot.setCurrentIndex(hand_idx)
        self.assertEqual(self.tab.equip_group.currentData(), "陷阵勇志")
        visible_hand = set(egrid.visible_keys())
        self.assertIn(CLOUD_RING, visible_hand)
        self.assertTrue(
            all(
                EQUIPMENT_TARGETS_BY_ID[k].slot == 5 and EQUIPMENT_TARGETS_BY_ID[k].group_name == "陷阵勇志"
                for k in visible_hand
            )
        )

        weapon_idx = next(i for i in range(self.tab.equip_slot.count()) if self.tab.equip_slot.itemData(i) == 1)
        self.tab.equip_slot.setCurrentIndex(weapon_idx)
        self.assertEqual(self.tab.equip_group.currentData(), "陷阵勇志")
        self.assertEqual(self.tab.equip_group.count(), all_group_count)
        self.assertEqual(egrid.count(), 0)
        self.tab.equip_group.setCurrentIndex(0)

        # Rarity filter on weapons: Gold (4) vs Blue (2)
        gold_idx = self.tab.equip_rarity.findData(4)
        self.tab.equip_rarity.setCurrentIndex(gold_idx)
        gold_weapons = set(egrid.visible_keys())
        self.assertIn(GOLD_BLADE, gold_weapons)
        self.assertNotIn(SWORD, gold_weapons)
        self.assertTrue(all(EQUIPMENT_TARGETS_BY_ID[k].rarity == 4 for k in gold_weapons))
        blue_idx = self.tab.equip_rarity.findData(2)
        self.tab.equip_rarity.setCurrentIndex(blue_idx)
        blue_weapons = set(egrid.visible_keys())
        self.assertIn(SWORD, blue_weapons)
        self.assertNotIn(GOLD_BLADE, blue_weapons)
        self.tab.equip_rarity.setCurrentIndex(0)

        # Reset slot to All and test pinyin initials for both item name ("yxy" -> 云霞涌) and set name ("wtzxg" -> 无套装效果)
        self.tab.equip_slot.setCurrentIndex(0)
        self.tab.search.setText("yxy")
        found_item = set(egrid.visible_keys())
        self.assertIn(CLOUD_RING, found_item)
        self.tab.search.setText("wtzxg")
        found_group = set(egrid.visible_keys())
        self.assertIn(GOLD_BLADE, found_group)
        self.assertTrue(all(EQUIPMENT_TARGETS_BY_ID[k].group_name == "无套装效果" for k in found_group))

    def test_account_change_cancels_open_dialog_and_preserves_new_owners_requests(self):
        def change_owner():
            with self.store.edit() as ledger:
                ledger.rebind("other")
                ledger.snapshot({WOOD: 60})
                ledger.request(BOARD, 2)
            self.tab._tick(force=True)
            return True

        with patch.object(Dialog, "exec", side_effect=change_owner):
            self.tab._choose_quantity(BOARD, 1, False)
        self.assertEqual([req.quantity for req in self.store.read().pending], [2])
        self.assertEqual(self.store.read().account, "other")

    def test_equipment_edits_respect_active_production_and_recheck_after_dialog(self):
        self.inventory_task()
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 2)
        self.tab._tick(force=True)
        self.tab._track_update(self.executor.onetime_tasks[1])
        with patch.object(Dialog, "exec") as show:
            self.tab._equip_dialog(CLOUD_RING)
        show.assert_not_called()
        self.tab._updating = None

        def change_while_open():
            with self.store.edit() as state:
                state.request_equipment(CLOUD_RING, 20)
            return True

        with patch.object(Dialog, "exec", side_effect=change_while_open):
            self.tab._equip_dialog(CLOUD_RING)
        self.assertEqual(self.store.read().equip_requests[0].quantity, 20)
        self.assertIn("运行记录已变化", self.tab.message.text())
        self.tab._tick(force=True)

    def test_unknown_forge_click_requires_explicit_review_before_relaunch(self):
        _, controller = self.inventory_task()
        production = self.executor.onetime_tasks[1]
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 3)
            req = state.equip_requests[0]
            req.status = ForgeStatus.UNCONFIRMED.value
            req.baseline, req.current, req.checked, req.in_flight = 6, 7, True, 2
            req.done = 1
        self.tab._tick(force=True)
        self.assertEqual(self.tab._equip_status(req)[0], ForgeStatus.UNCONFIRMED.value)
        with patch.object(Dialog, "exec", return_value=False) as show:
            self.tab._equip_dialog(CLOUD_RING)
            show.assert_not_called()
            self.tab._launch(False)
            show.assert_called_once()
        self.assertFalse(controller.is_task_pending(production))
        self.assertEqual(self.store.read().equip_requests, [req])
        with patch.object(Dialog, "exec", return_value=True):
            self.tab._launch(False)
        self.assertTrue(controller.is_task_pending(production))
        saved = self.store.read().equip_requests[0]
        self.assertFalse(saved.needs_review)
        self.assertEqual((saved.in_flight, saved.baseline, saved.current, saved.done), (0, 6, 7, 1))
        self.tab._stop()

    def test_equipment_order_edit_details_and_cancel(self):
        self.tab.tabs.set_current("equipment")
        self.assertTrue(self.tab.equip_grid.index_for_key(CLOUD_RING).isValid())

        def place_order(dialog: Dialog) -> bool:
            self.assertEqual(dialog.ok_button.text(), "确认")
            self.assertEqual(dialog.cancel_button.text(), "取消")
            self.assertFalse(any(btn.text() == "删除" for btn in dialog.findChildren(Button)))
            self.assertFalse(any("织造图谱" in lbl.text() for lbl in dialog.findChildren(Label)))
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertEqual(box.value(), 1)
            self.assertEqual(box.minus_button.text(), "MIN")
            self.assertEqual(box.plus_button.text(), "MAX")
            next(btn for btn in dialog.findChildren(Button) if btn.text() == "+5").click()
            self.assertEqual(box.value(), 6)
            recipe_table = dialog.findChild(Table)
            assert recipe_table is not None
            self.assertGreater(recipe_table.rowCount(), 0)
            first_cell = recipe_table.item(0, 0)
            assert first_cell is not None
            self.assertFalse(first_cell.icon().isNull())
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=place_order):
            self.tab.equip_grid.item_activated.emit(CLOUD_RING)

        # Stay on equipment tab after confirm.
        self.assertEqual(self.tab.tabs.current_key(), "equipment")
        self.tab.tabs.set_current("details")
        self.assertEqual(self.tab.tabs.item("details").count_label.text(), "1")
        self.assertTrue(self.tab.continue_button.isEnabled())
        self.assertTrue(self.tab.cancel_button.isVisible())
        self.assertEqual(self.tab.details.rowCount(), 1)
        self.assertEqual(self.tab.details.item(0, 1).text(), "—")
        self.assertEqual(self.tab.details.item(0, 3).text(), "6")
        self.assertEqual(self.tab.history.rowCount(), 1)
        self.assertEqual(self.tab.history.item(0, 1).text(), "装备锻造")
        self.assertEqual(self.tab.history.item(0, 2).text(), "0 / 6")

        # Simulate mid-run progress persisted to store
        with self.store.edit() as state:
            req = state.equip_requests[0]
            req.baseline = 15
            req.current = 17
            req.checked = True
            req.done = 2
            req.in_flight = 3
            req.recipe = EQUIPMENT_TARGETS_BY_ID[CLOUD_RING].candidates[0].recipe_key
            req.status = ForgeStatus.IN_PROGRESS.value
            state.equip_stock[CLOUD_RING] = 17
        self.tab._tick()
        self.assertEqual(self.tab.details.item(0, 1).text(), "17")
        self.assertEqual(self.tab.details.item(0, 2).text(), "3")
        self.assertEqual(self.tab.details.item(0, 3).text(), "1")
        self.assertIn("制作中", self.tab.details.item(0, 4).text())
        self.assertEqual(self.tab.history.item(0, 2).text(), "2 / 6")
        # Equipment cards stay unified with item cards: no top-left pending badge and bottom shows stock.
        self.tab.tabs.set_current("equipment")
        active_card = self.tab.equip_grid.row_data(CLOUD_RING)
        self.assertIsNotNone(active_card)
        self.assertEqual(active_card[2], "")
        self.assertEqual(active_card[4], "17")
        self.tab.tabs.set_current("details")

        # Double-click in details to edit quantity from 6 -> 4 (preserving done=2); no delete button.
        def edit_order(dialog: Dialog) -> bool:
            self.assertFalse(any(btn.text() == "删除" for btn in dialog.findChildren(Button)))
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertEqual(box.value(), 6)
            box.setValue(4)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=edit_order):
            self.tab.details.cellDoubleClicked.emit(0, 0)
        self.assertEqual(self.store.read().equip_requests[0].quantity, 4)
        self.assertEqual(self.store.read().equip_requests[0].done, 2)
        self.assertEqual(self.tab.history.item(0, 2).text(), "2 / 4")

        # Clearing pending requests via cancel_button removes equip_requests while keeping counted stock "17".
        with patch.object(Dialog, "exec", return_value=True):
            self.tab.cancel_button.click()
        self.assertEqual(self.store.read().equip_requests, [])
        self.assertEqual(self.tab.details.rowCount(), 0)
        self.assertFalse(self.tab.continue_button.isEnabled())
        self.tab.tabs.set_current("equipment")
        updated_data = self.tab.equip_grid.row_data(CLOUD_RING)
        self.assertIsNotNone(updated_data)
        self.assertEqual(updated_data[0], 17)
        self.assertEqual(updated_data[2], "")
        self.assertEqual(updated_data[4], "17")

    def test_edit_equipment_max_preserves_existing_done_progress(self):
        # Request is 3/5 done, and current stock can forge exactly 1 more CLOUD_RING.
        with self.store.edit() as state:
            state.snapshot({313011: 5, 353002: 5, 702: 200, 353007: 16, 353012: 8})
            state.equip_requests.append(
                EquipRequest(item=CLOUD_RING, quantity=5, baseline=15, done=3, current=18, checked=True)
            )
        self.tab._tick(force=True)

        def click_max(dialog: Dialog) -> bool:
            box = dialog.findChild(NumberBox)
            table = dialog.findChild(Table)
            assert box is not None and table is not None
            self.assertEqual(box.value(), 5)
            self.assertTrue(box.plus_button.isEnabled())
            box.plus_button.click()
            # Target becomes done(3) + extra(1) = 4, NOT 1!
            self.assertEqual(box.value(), 4)
            # Live preview reflects the 1 remaining craft with zero shortfall.
            for r in range(table.rowCount()):
                missing_cell = table.item(r, 3)
                assert missing_cell is not None
                self.assertEqual(missing_cell.text(), "—")
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=click_max):
            self.tab._equip_dialog(CLOUD_RING)
        req = self.store.read().equip_requests[0]
        self.assertEqual((req.done, req.quantity, req.baseline), (3, 4, 15))

        # When stock cannot forge any more (extra=0), MAX is disabled so existing progress is never wiped.
        with self.store.edit() as state:
            state.snapshot({})
        self.tab._tick(force=True)

        def verify_max_disabled(dialog: Dialog) -> bool:
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertFalse(box.plus_button.isEnabled())
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=verify_max_disabled):
            self.tab._equip_dialog(CLOUD_RING)

    def test_lazy_startup_and_per_tab_dirty_sync(self):
        fresh = HomeTerminalTab(self.store)
        fresh.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        try:
            self.assertFalse(fresh.grid.has_data)
            self.assertFalse(fresh.equip_grid.has_data)
            self.assertEqual(fresh.details.rowCount(), 0)
            self.assertEqual(fresh.rules.rowCount(), 0)
            fresh.resize(860, 630)
            fresh.show()
            self.app.processEvents()
            self.assertEqual(fresh.grid.count(), len(BACKPACK_ITEMS) + len(FOOD_PRIORITIES))
            self.assertFalse(fresh.equip_grid.has_data)
            fresh.tabs.set_current("equipment")
            self.assertEqual(fresh.equip_grid.count(), 132)
            with patch.object(fresh.grid, "populate") as repopulate:
                fresh.tabs.set_current("inventory")
                repopulate.assert_not_called()
        finally:
            fresh.close()
            fresh.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_virtual_model_updates_in_place_preserving_scroll_and_selection(self):
        grid = self.tab.grid
        sb = grid.verticalScrollBar()
        sb.setValue(480)
        self.app.processEvents()
        self.assertEqual(sb.value(), 480)
        visible_idx = grid.indexAt(QPoint(24, 24))
        self.assertTrue(visible_idx.isValid())
        selected_key = visible_idx.data(KEY)
        grid.setCurrentIndex(visible_idx)
        self.app.processEvents()
        scroll_before = sb.value()
        self.assertGreater(scroll_before, 0)
        resets = []
        changes = []
        grid.model().modelReset.connect(lambda: resets.append(1))
        grid.model().dataChanged.connect(lambda *_: changes.append(1))
        with self.store.edit() as state:
            state.snapshot({WOOD: 75})
        self.tab._tick()
        self.assertEqual(resets, [])
        self.assertEqual(len(changes), 1)
        self.assertEqual(sb.value(), scroll_before)
        self.assertEqual(grid.currentIndex().data(KEY), selected_key)
        self.assertEqual(grid.row_data(WOOD)[0], 75)

    def test_async_icon_store_deduplicates_paths_and_survives_widget_teardown(self):
        self.assertEqual(icon_path(MEATBALLS), icon_path(HIGH))
        self.assertEqual(icon_path(MEATBALLS), icon_path(LOW))
        self.assertIs(item_icon(MEATBALLS), item_icon(HIGH))
        store = icon_store()
        store.clear_cache()
        pm = QPixmap(self.tab.grid.viewport().size())
        self.tab.grid.viewport().render(pm)
        # First cold paint queues async decode without blocking to load all 229 files.
        self.assertLess(len(store._pixmaps), 10)
        import time

        deadline = time.monotonic() + 5.0
        while store.has_pending() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertIsNotNone(store.pixmap(icon_path(WOOD), 54))

        # Destroying a tab while icons are decoding must not raise or crash.
        store.clear_cache()
        ephemeral = HomeTerminalTab(self.store)
        ephemeral.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        ephemeral.resize(860, 630)
        ephemeral.show()
        self.app.processEvents()
        ephemeral.grid.viewport().render(QPixmap(ephemeral.grid.viewport().size()))
        ephemeral.close()
        ephemeral.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        deadline = time.monotonic() + 5.0
        while store.has_pending() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()

    def test_rule_dialog_model_combo_filters_and_avoids_full_icon_decode_on_popup(self):
        import time

        store = icon_store()
        store.clear_cache()

        def inspect_dialog(dialog: Dialog) -> bool:
            combo = dialog.findChild(SearchableChoiceBox)
            assert combo is not None
            self.assertTrue(combo.isEditable())
            edit = combo.lineEdit()
            assert edit is not None
            self.assertEqual(combo.count(), len(TERMINAL_RECIPES))
            combo_view = combo.view()
            self.assertIsInstance(combo_view, QListView)
            assert isinstance(combo_view, QListView)
            self.assertTrue(combo_view.uniformItemSizes())
            self.assertTrue(combo.popup_view().uniformItemSizes())
            combo.showPopup()
            self.app.processEvents()
            combo.hidePopup()
            # Only current selection + visible popup rows are queued, never all 424 icons.
            queued_total = len(store._pixmaps) + len(store._in_flight) + len(store._pending)
            self.assertLess(queued_total, 60)
            edit.setText("ruanmub")
            deadline = time.monotonic() + 5.0
            while store.has_pending() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
            self.assertEqual(edit.text(), "ruanmub")
            self.assertEqual(combo.currentData(), BOARD)
            self.assertTrue(dialog.ok_button.isEnabled())
            combo._commit_popup_row(0)
            self.assertEqual(combo.currentData(), BOARD)
            self.assertEqual(combo.count(), len(TERMINAL_RECIPES))
            edit.setText("普通派派粉")
            self.assertEqual(combo.currentData(), 1400601)
            self.assertEqual(combo.currentData(Qt.ItemDataRole.DisplayRole), "普通派派粉  1★")
            self.assertEqual(combo.choice_model.item_at(combo.choice_model.find_key(1400601)).label, "普通派派粉")
            self.assertEqual(combo.choice_model.item_at(combo.choice_model.find_key(1400601)).grade, 1)
            edit.setText("★")
            self.assertEqual(combo.count(), 0)
            edit.setText("zzzz_nonexistent_item")
            self.assertEqual(combo.count(), 0)
            self.assertIsNone(combo.currentData())
            self.assertTrue(combo.isEnabled())
            self.assertFalse(dialog.ok_button.isEnabled())
            edit.setText("")
            self.assertIsNone(combo.currentData())
            self.assertFalse(dialog.ok_button.isEnabled())
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=inspect_dialog):
            self.tab._rule_dialog()

    def test_searchable_choice_box_keyboard_focus_highlight_and_geometry(self):
        from PySide6.QtWidgets import QScrollArea, QVBoxLayout, QWidget

        from src.gui.home_item_grid import ChoiceItem

        scroll = QScrollArea()
        scroll.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        container = QWidget()
        layout = QVBoxLayout(container)
        combo = SearchableChoiceBox(searchable=True, chinese=True, placeholder="搜索", empty_text="无匹配")
        rows = [
            ChoiceItem(
                key=f"k{i}",
                label=f"普通星临者素肉丸{i}" if i == 0 else f"优质星临者素肉丸{i}",
                norm_label=f"普通星临者素肉丸{i}" if i == 0 else f"优质星临者素肉丸{i}",
            )
            for i in range(12)
        ]
        combo.set_choices(rows, with_icons=False)
        combo.select_key("k1")
        layout.addWidget(combo)
        spacer = QWidget()
        spacer.setFixedHeight(800)
        layout.addWidget(spacer)
        scroll.setWidget(container)
        scroll.resize(400, 200)
        scroll.show()
        self.app.processEvents()
        self.addCleanup(scroll.close)

        edit = combo.lineEdit()
        assert edit is not None
        # 1. Preserve original committed highlight when still matching a non-empty query.
        edit.setText("星临者素肉丸")
        self.assertEqual(combo.currentData(), "k1")
        self.assertTrue(combo.is_popup_visible())

        # 2. Combo-level KeyPress (Down/Up/Enter/Esc) and FocusOut work via Qt's focus proxy.
        QCoreApplication.sendEvent(
            combo, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
        )
        self.assertEqual(combo.currentData(), "k2")
        QCoreApplication.sendEvent(
            combo, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        )
        self.assertEqual(combo.currentData(), "k1")
        QCoreApplication.sendEvent(
            combo, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        )
        self.assertFalse(combo.is_popup_visible())
        self.assertEqual(combo.currentData(), "k1")
        self.assertEqual(edit.text(), "优质星临者素肉丸1")

        # Typing + Enter on combo commits highlighted item.
        edit.setText("素肉丸3")
        self.assertTrue(combo.is_popup_visible())
        self.assertEqual(combo.currentData(), "k3")
        QCoreApplication.sendEvent(
            combo, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        )
        self.assertFalse(combo.is_popup_visible())
        self.assertEqual(combo.currentData(), "k3")
        self.assertEqual(edit.text(), "优质星临者素肉丸3")

        # Typing + FocusOut on combo closes popup and commits highlighted match.
        edit.setText("素肉丸4")
        self.assertTrue(combo.is_popup_visible())
        QCoreApplication.sendEvent(combo, QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.TabFocusReason))
        self.assertFalse(combo.is_popup_visible())
        self.assertEqual(combo.currentData(), "k4")
        self.assertEqual(edit.text(), "优质星临者素肉丸4")

        # 3. Scrolling an enclosing QScrollArea hides the open popup.
        combo.showPopup()
        self.assertTrue(combo.is_popup_visible())
        scroll.verticalScrollBar().setValue(40)
        self.assertFalse(combo.is_popup_visible())

        # 4. Constrained screen geometry shrinks popup to the larger side without overlapping anchor.
        fake_screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 800, 600))
        with (
            patch.object(combo, "screen", return_value=fake_screen),
            patch.object(combo, "mapToGlobal", return_value=QPoint(100, 300)),
            patch.object(combo, "height", return_value=32),
            patch.object(combo, "width", return_value=240),
        ):
            self.assertTrue(combo._search_popup.sync_content(combo))
            pop_geo = combo._search_popup.geometry()
            anchor_geo = QRect(100, 300, 240, 32)
            self.assertFalse(pop_geo.intersects(anchor_geo))
            self.assertTrue(QRect(0, 0, 800, 600).contains(pop_geo))


class ForgeCascadeAndLocaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-test", "-platform", "offscreen"])

    def test_cascading_dropdown_supports_two_three_and_four_levels(self):
        three_cfg: dict[str, object] = {"equip": "equip_50016"}
        three_editor = GroupedDropDownEditor(
            {"equip": "desc"},
            three_cfg,
            "equip",
            EQUIPMENT_OPTION_GROUPS,
            EQUIPMENT_OPTION_LABELS,
        )
        self.addCleanup(three_editor.deleteLater)
        self.assertEqual(three_editor.button.text(), "历战勇士之剑")
        root_menu = three_editor.button.menu()
        assert isinstance(root_menu, QMenu)
        slot_menus = {action.text(): action.menu() for action in root_menu.actions()}
        self.assertEqual(list(slot_menus), ["武器", "上装", "下装", "头饰", "手饰"])
        leaf_actions = []
        for slot_name, slot_menu in slot_menus.items():
            assert isinstance(slot_menu, QMenu)
            group_menus = {action.text(): action.menu() for action in slot_menu.actions()}
            self.assertEqual(list(group_menus), list(EQUIPMENT_OPTION_GROUPS[slot_name]))
            for group_menu in group_menus.values():
                assert isinstance(group_menu, QMenu)
                leaf_actions.extend(group_menu.actions())
        self.assertEqual(len(leaf_actions), 132)
        self.assertEqual([action.data() for action in leaf_actions], list(EQUIPMENT_TARGETS))

        handwear_menu = slot_menus["手饰"]
        assert isinstance(handwear_menu, QMenu)
        valor_menu = next(a.menu() for a in handwear_menu.actions() if a.text() == "陷阵勇志")
        assert isinstance(valor_menu, QMenu)
        cloud_action = next(a for a in valor_menu.actions() if a.text() == "云霞涌")
        cloud_action.trigger()
        self.assertEqual(three_cfg["equip"], "equip_50045")
        self.assertEqual(three_editor.button.text(), "云霞涌")

        two_cfg: dict[str, object] = {"recipe": "azure_thunder_guard_1"}
        two_editor = GroupedDropDownEditor(
            {"recipe": "desc"},
            two_cfg,
            "recipe",
            FORGING_OPTION_GROUPS,
            FORGING_OPTION_LABELS,
        )
        self.addCleanup(two_editor.deleteLater)
        two_menu = two_editor.button.menu()
        assert isinstance(two_menu, QMenu)
        gale_sub = next(a.menu() for a in two_menu.actions() if a.text() == "长风之护")
        assert isinstance(gale_sub, QMenu)
        gale_sub.actions()[0].trigger()
        self.assertEqual(two_cfg["recipe"], "gale_guard_4")
        self.assertEqual(two_editor.button.text(), "长风之护 IV")

        four_cfg: dict[str, object] = {"k": "v1"}
        four_editor = GroupedDropDownEditor(
            None,
            four_cfg,
            "k",
            {"L1": {"L2": {"L3": ["v1", "v2"]}}},
            {"v1": "选项一", "v2": "选项二"},
        )
        self.addCleanup(four_editor.deleteLater)
        four_menu = four_editor.button.menu()
        assert isinstance(four_menu, QMenu)
        l1 = four_menu.actions()[0].menu()
        assert isinstance(l1, QMenu)
        l2 = l1.actions()[0].menu()
        assert isinstance(l2, QMenu)
        l3 = l2.actions()[0].menu()
        assert isinstance(l3, QMenu)
        l3.actions()[1].trigger()
        self.assertEqual(four_cfg["k"], "v2")
        self.assertEqual(four_editor.button.text(), "选项二")

    def test_forge_runner_notifies_super_queue_session_progress(self):
        member = Member("task", "dummy", stall_timeout=900)
        queue = Scheduler(State(Plan((member,), production=False)))
        run = queue.acquire(member.id, 10.0)
        clock = 0.0
        host = Mock(active_time=lambda: clock)
        session = MemberSession(host, queue, run)
        clock = 500.0
        session.check()
        self.assertEqual(run.idle, 500.0)
        task = HomeInventoryTask(Mock(), SimpleNamespace(tr=str))
        task.__dict__["queue_context"] = session
        ForgeRunner(task)._notify_queue_progress()
        self.assertEqual(run.idle, 0.0)
        self.assertEqual(run.active, 500.0)

    def test_all_six_locales_translate_terminal_equipment_ui_slots_groups_statuses_and_132_items(self):
        second_level_groups = {group for sub in EQUIPMENT_OPTION_GROUPS.values() for group in sub}
        required_msgids = (
            {
                "道具",
                "装备",
                "全部分类",
                "全部建筑",
                "全部部位",
                "全部套装",
                "全部稀有度",
                "搜索装备、套装、全拼或首字母",
                "搜索装备或套装",
                "共 {count} 件装备",
                "没有匹配的装备",
                "制作时按目标部位自动盘点",
                "上次盘点",
                "上次盘点 {count}",
                "首选配方",
                "道具制作",
                "装备制作",
                "编辑装备请求",
                "已入包 {done} / {quantity}",
                "在开工盘点的起始件数基础上新增制作，新入包满设定件数即停，不消耗织造图谱。",
                "配方",
                "掉率",
                "微粒消耗",
                "装备锻造",
                "正在盘点并锻造目标装备…",
                "正在锻造目标装备…",
                "已停止。未完成的装备请求已保留。",
                "{status}，已保留装备请求。",
                "部分装备未能完成，已保留请求。",
                "部分请求原料不足或未解锁，已保留请求。",
                "背包相对开工前的净增量达到请求数量时，制作即完成。",
                "装备在开工盘点的起始件数基础上按新增入包件数核销。双击装备行可修改数量。",
                "还没有制作请求。请在道具或装备页选择目标。",
                "锻造铺",
            }
            | {status.value for status in ForgeStatus}
            | set(EQUIPMENT_SLOTS.values())
            | set(EQUIPMENT_RARITIES.values())
            | set(ITEM_RARITIES.values())
            | set(UNSET_EQUIPMENT_GROUPS.values())
            | {name for name, _ in ITEM_BAG_CATEGORIES}
            | {building.display_name for building in TERMINAL_BUILDINGS}
            | second_level_groups
            | set(FORGING_OPTION_LABELS.values())
            | set(EQUIPMENT_OPTION_LABELS.values())
        )
        ensure_mo_compiled()
        all_catalogs = load_catalogs()
        for locale, catalog in all_catalogs.items():
            with self.subTest(locale=locale):
                compiled = read_mo(mo_path_for(locale))
                missing = sorted(msgid for msgid in required_msgids if not catalog.get(msgid))
                self.assertEqual(missing, [], f"Missing or empty translations in {locale}: {missing[:5]}")
                self.assertEqual(catalog, compiled)

        ja_catalog = all_catalogs["ja_JP"]
        self.assertEqual(
            {slot: ja_catalog[slot] for slot in ("武器", "上装", "下装", "头饰", "手饰")},
            {
                "武器": "武器",
                "上装": "トップス",
                "下装": "ボトムス",
                "头饰": "ヘッドアクセサリー",
                "手饰": "腕飾り",
            },
        )
        self.assertEqual(
            {
                name: ja_catalog[name]
                for name in (
                    "长空协奏",
                    "星月齐音",
                    "藏锋破势",
                    "昂扬巡礼",
                    "行旅磨锋",
                    "陷阵勇志",
                    "摧锋",
                    "隙间锐影",
                    "愈伤的慈悲",
                    "复奏之章",
                )
            },
            {
                "长空协奏": "大空の調べ",
                "星月齐音": "星月の和音",
                "藏锋破势": "秘刃の破勢",
                "昂扬巡礼": "反復の楽章",
                "行旅磨锋": "旅路の錬磨",
                "陷阵勇志": "破陣の勇志",
                "摧锋": "鋒砕き",
                "隙间锐影": "隙をつく影",
                "愈伤的慈悲": "慈悲の光",
                "复奏之章": "反復の奏で",
            },
        )
