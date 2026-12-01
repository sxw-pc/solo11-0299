"""Simulate a one-unit hose that pushes prior contents into a named cup.

The hose has no outlet of its own: a push deposits the material it already
holds into the chosen cup and leaves the newly drawn material in the hose.
That last charge is *not* shipped, so a cup can only be sealed with the
material pushed in *before* it.  Work orders arrive as real broker claims
(``wire`` packets); planning is read-only, while execution goes through the
physical ``push`` and ``seal`` entry points only.
"""

from collections import deque
import json
import sqlite3
from contextlib import closing

from .engine import Refused, encode, integer, require, text
from .stockroom import Stockroom, withdraw
from .wire import unpack


PUSHES_CEILING = 6
CUPS_CEILING = 2
MATERIALS_CEILING = 3


class Filler:
    def __init__(self, path, prime):
        self.path = path
        self.stock = Stockroom(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS hose (id INTEGER PRIMARY KEY, material TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO hose VALUES (1,?)', (text(prime),))
            db.execute('CREATE TABLE IF NOT EXISTS units (cup TEXT, material TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS sealed_cups (cup TEXT PRIMARY KEY, receipt TEXT NOT NULL)')

    # -- physical operations -------------------------------------------------

    def push(self, material, cup):
        cup = text(cup)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                require(db.execute('SELECT 1 FROM sealed_cups WHERE cup=?', (cup,)).fetchone() is None,
                        'filler_cup_sealed')
                previous = db.execute('SELECT material FROM hose WHERE id=1').fetchone()[0]
                withdraw(db, material)
                db.execute('INSERT INTO units VALUES (?,?)', (cup, previous))
                db.execute('UPDATE hose SET material=? WHERE id=1', (material,))
                return {'cup': cup, 'deposited': previous, 'hose': material}

    @staticmethod
    def _contents(db, cup):
        return dict(db.execute('SELECT material,count(*) FROM units WHERE cup=? GROUP BY material', (cup,)))

    def contents(self, cup):
        with closing(sqlite3.connect(self.path)) as db:
            return self._contents(db, text(cup))

    def hose(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT material FROM hose WHERE id=1').fetchone()[0]

    @staticmethod
    def _seals(db):
        return {cup: json.loads(receipt)
                for cup, receipt in db.execute('SELECT cup,receipt FROM sealed_cups ORDER BY cup')}

    def seals(self):
        with closing(sqlite3.connect(self.path)) as db:
            return self._seals(db)

    def seal_record(self, cup):
        return self.seals().get(text(cup))

    def snapshot(self):
        """Complete physical state, used to bind a plan to its starting point."""
        with closing(sqlite3.connect(self.path)) as db:
            units = {}
            for cup, material, count in db.execute(
                    'SELECT cup,material,count(*) FROM units GROUP BY cup,material ORDER BY cup,material'):
                units.setdefault(cup, {})[material] = count
            hose = db.execute('SELECT material FROM hose WHERE id=1').fetchone()[0]
            seals = self._seals(db)
            stock = dict(db.execute('SELECT material,count FROM stock WHERE count>0 ORDER BY material'))
        return {'hose': hose, 'units': units, 'stock': stock, 'sealed': seals}

    def seal(self, packet):
        dispatch = unpack(packet)['dispatch']
        payload = dispatch['payload']
        cup = text(payload['cup'])
        target = {text(k): integer(v, 1) for k, v in payload['units'].items()}
        require(bool(target), 'filler_recipe_empty')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                actual = self._contents(db, cup)
                require(actual == target, 'filler_recipe_mismatch')
                receipt = {'cup': cup, 'units': actual, 'record_hash': dispatch['record_hash']}
                old = db.execute('SELECT receipt FROM sealed_cups WHERE cup=?', (cup,)).fetchone()
                require(old is None or json.loads(old[0]) == receipt, 'filler_cup_sealed')
                if old is None:
                    db.execute('INSERT INTO sealed_cups VALUES (?,?)', (cup, encode(receipt)))
                return receipt

    # -- work-order orchestration -------------------------------------------

    def plan(self, packets, *, prefer=None, max_pushes=PUSHES_CEILING):
        """Return a read-only plan fulfilling an inclusion-maximal set of cups.

        ``packets`` are real claim packets (bytes) or a mapping of name to
        packet.  No physical action is taken here.  ``prefer`` names a cup the
        floor manager wants kept first when several maximal deliveries exist.
        """
        return plan_filling(self, packets, prefer=prefer, max_pushes=max_pushes)

    def execute(self, plan):
        """Carry out a plan strictly through the push and seal entry points."""
        return execute_filling(self, plan)

    def orchestrate(self, packets, *, prefer=None, max_pushes=PUSHES_CEILING):
        """Plan and then execute work orders in one call."""
        return execute_filling(self, plan_filling(self, packets, prefer=prefer, max_pushes=max_pushes))

    def reachable_sets(self, packets, *, max_pushes=PUSHES_CEILING):
        """Enumerate every physically reachable set of sealable cups (read-only).

        Used to confirm that a chosen delivery is inclusion-maximal: it must
        not be contained in any larger set reachable under the same claim.
        """
        orders = _orders(packets)
        snapshot = self.snapshot()
        done, pending, _blocked = _order_delivery(snapshot, orders)
        candidates, _recipes = _simulate(snapshot['hose'], _freeze_units(snapshot['units']),
                                         dict(snapshot['stock']), pending,
                                         frozenset(snapshot['sealed']), max_pushes)
        return sorted((frozenset(done) | seals for seals in candidates),
                      key=lambda cups: (len(cups), sorted(cups)))


# -- planning ---------------------------------------------------------------


def _as_packet_list(packets):
    if isinstance(packets, (bytes, bytearray)):
        items = [packets]
    elif isinstance(packets, dict):
        items = list(packets.values())
    else:
        require(isinstance(packets, (list, tuple)), 'filler_invalid_orders')
        items = list(packets)
    require(bool(items), 'filler_no_orders')
    return items


def _orders(packets):
    """Validate genuine claim packets and extract one work order per cup."""
    orders, seen = [], {}
    for packet in _as_packet_list(packets):
        require(isinstance(packet, (bytes, bytearray)), 'filler_invalid_orders')
        packet = bytes(packet)
        dispatch = unpack(packet)['dispatch']
        payload = dispatch['payload']
        require(isinstance(payload, dict), 'filler_invalid_order')
        cup = text(payload['cup'])
        units = {text(k): integer(v, 1) for k, v in payload['units'].items()}
        require(bool(units), 'filler_recipe_empty')
        require('record_hash' in dispatch, 'filler_invalid_order')
        order = {'cup': cup, 'units': units, 'packet': packet,
                 'record_hash': text(dispatch['record_hash'])}
        if cup in seen:
            prior = seen[cup]
            require(prior['units'] == units and prior['record_hash'] == order['record_hash'],
                    'filler_duplicate_cup', cup=cup)
            continue
        seen[cup] = order
        orders.append(order)
    require(len(orders) <= CUPS_CEILING, 'filler_too_many_cups')
    materials = {material for order in orders for material in order['units']}
    require(len(materials) <= MATERIALS_CEILING, 'filler_too_many_materials')
    return orders


def _freeze_units(units):
    return frozenset((cup, frozenset(materials.items()))
                     for cup, materials in units.items() if materials)


def _thaw_units(frozen):
    return {cup: dict(materials) for cup, materials in frozen}


def _freeze_stock(stock):
    return frozenset((material, count) for material, count in stock.items() if count > 0)


def _thaw_stock(frozen):
    return dict(frozen)


def _order_delivery(snapshot, orders):
    """Split orders into already sealed, pending and impossible ones."""
    sealed = snapshot['sealed']
    done, pending, blocked = [], [], []
    for order in orders:
        cup = order['cup']
        if cup in sealed:
            record = sealed[cup]
            if record.get('units') == order['units'] and record.get('record_hash') == order['record_hash']:
                done.append(cup)
            else:
                # A sealed cup can never be re-filled; the old receipt wins.
                blocked.append(cup)
        else:
            pending.append(order)
    return done, pending, blocked


def _simulate(hose, units, stock, pending, sealed_cups, max_pushes):
    """Breadth-first search over legal pushes and seals.

    Returns every action sequence seen for each set of newly sealed cups.  The
    state key is the whole physical configuration, so a state already expanded
    at a lower push count need not be expanded again.
    """
    recipes = {order['cup']: order['units'] for order in pending}
    pending_cups = sorted(recipes)
    initial_units = _thaw_units(units)
    for cup in pending_cups:
        initial_units.setdefault(cup, {})
    start = (text(hose), _freeze_units(initial_units), _freeze_stock(stock),
             frozenset(existing for existing in sealed_cups))
    candidates = {}  # newly sealed cups -> {canonical actions: action tuple}
    queue = deque([(start, (), 0)])
    best_used = {start: 0}
    branches = 0
    while queue:
        state, actions, used = queue.popleft()
        if used > best_used.get(state, used):
            continue
        current_hose, frozen_units, frozen_stock, frozen_seals = state
        current_units = _thaw_units(frozen_units)
        current_stock = _thaw_stock(frozen_stock)
        new_seals = frozen_seals - sealed_cups
        candidates.setdefault(new_seals, {})[encode(actions)] = actions

        def visit(branch, branch_actions, branch_used):
            nonlocal branches
            if best_used.get(branch, branch_used + 1) > branch_used:
                best_used[branch] = branch_used
                queue.append((branch, branch_actions, branch_used))
                branches += 1

        available = sorted((material, count) for material, count in current_stock.items() if count > 0)
        # Sealing is free; do it before further pushes so short plans win.
        for cup in pending_cups:
            if cup in frozen_seals:
                continue
            if current_units.get(cup, {}) == recipes[cup]:
                visit((current_hose, _freeze_units(current_units), _freeze_stock(current_stock),
                       frozen_seals | {cup}), actions + ({'op': 'seal', 'cup': cup},), used)
        if used >= max_pushes:
            continue
        open_cups = [cup for cup in pending_cups if cup not in frozen_seals]
        for material, count in available:
            for cup in open_cups:
                step_units = dict(current_units)
                charges = dict(step_units.get(cup, {}))
                charges[current_hose] = charges.get(current_hose, 0) + 1
                step_units[cup] = charges
                step_stock = dict(current_stock)
                step_stock[material] = count - 1
                visit((material, _freeze_units(step_units), _freeze_stock(step_stock), frozen_seals),
                      actions + ({'op': 'push', 'material': material, 'cup': cup},), used + 1)
        require(branches < 500000, 'filler_plan_too_complex')
    return candidates, recipes


def _preference_key(delivered, prefer):
    preferred = [prefer] if isinstance(prefer, str) else list(prefer or [])
    for index, cup in enumerate(preferred):
        if cup in delivered:
            return (index, -len(delivered), tuple(sorted(delivered)))
    return (len(preferred), -len(delivered), tuple(sorted(delivered)))


def _charge_fit(units, recipes):
    """Count charges in still-open cups that are valid for their recipe."""
    fit = 0
    for cup, recipe in recipes.items():
        for material, count in units.get(cup, {}).items():
            if material in recipe:
                fit += count
    return fit


def _plan_end(hose, units, stock, actions):
    """Replay the physical pushes of an action sequence on an abstract state."""
    hose_out = hose
    stock_out = dict(stock)
    units_out = {cup: dict(materials) for cup, materials in units.items()}
    for action in actions:
        if action['op'] == 'push':
            charges = units_out.setdefault(action['cup'], {})
            charges[hose_out] = charges.get(hose_out, 0) + 1
            hose_out = action['material']
            stock_out[action['material']] = stock_out.get(action['material'], 0) - 1
    return hose_out, units_out, stock_out


def _rank_plan(candidate, *, hose, units, stock, recipes, prefer):
    """Choose among sequences that deliver the same cups.

    Prefer plans that put real material into both pending cups (so a stranded
    cup ends up with a genuine charge rather than nothing), then plans whose
    deposits are recipe-valid, then fewer pushes.  Where the physical results
    are equivalent, feed the preferred cup first so the floor manager's order
    is honoured; a canonical encoding keeps the choice deterministic.
    """
    sequence = tuple(candidate)
    _hose_out, units_out, _stock_out = _plan_end(hose, units, stock, sequence)
    charged = sum(1 for cup in recipes if units_out.get(cup))
    deposited = _charge_fit(units_out, recipes)
    pushes = sum(1 for action in sequence if action['op'] == 'push')
    fed_first = tuple(0 if action['cup'] == prefer else 1
                      for action in sequence if action['op'] == 'push')
    return (-charged, -deposited, pushes, fed_first,
            tuple(encode(action) for action in sequence))


def plan_filling(filler, packets, *, prefer=None, max_pushes=PUSHES_CEILING):
    """Plan a delivery without touching stock, hose or cups.

    Every reachable set of sealable cups is examined; only inclusion-maximal
    sets are eligible.  Among them ``prefer`` chooses which cup to keep first,
    then the larger delivery wins.  The returned plan carries the real claim
    packet for each cup it seals.
    """
    require(isinstance(max_pushes, int) and 0 < max_pushes <= PUSHES_CEILING,
            'filler_invalid_push_limit')
    orders = _orders(packets)
    snapshot = filler.snapshot()
    hose, units, stock = snapshot['hose'], snapshot['units'], dict(snapshot['stock'])
    done, pending, blocked = _order_delivery(snapshot, orders)
    sealed_cups = frozenset(snapshot['sealed'])
    candidates, recipes = _simulate(hose, _freeze_units(units), stock, pending, sealed_cups, max_pushes)

    pending_cups = {order['cup'] for order in pending}
    delivered = {frozenset(done) | seals: (seals, plans)
                 for seals, plans in candidates.items()}
    maximal = [entry for entry in delivered.items()
               if not any(other != entry[0] and entry[0] < other for other in delivered)]
    chosen = min(maximal, key=lambda entry: _preference_key(entry[0], prefer)) if maximal else None
    if chosen is None:
        final_delivery, new_seals, sequence = frozenset(done), frozenset(), ()
    else:
        final_delivery, (new_seals, sequences) = chosen
        # A set with no new seal is pure physical churn: deliver nothing rather
        # than push stock into cups that still cannot be sealed.
        sequence = () if not new_seals else min(sequences.values(), key=lambda candidate: _rank_plan(
            candidate, hose=hose, units=units, stock=stock, recipes=recipes, prefer=prefer))
    actions = [dict(action) for action in sequence]

    hose_out, units_out, stock_out = _plan_end(hose, units, stock, actions)
    stock_out = {material: count for material, count in stock_out.items() if count > 0}

    order_by_cup = {order['cup']: order for order in orders}
    packets_by_cup = {cup: order_by_cup[cup]['packet'] for cup in final_delivery if cup in order_by_cup}
    return {
        'actions': actions,
        'sealed': sorted(final_delivery),
        'newly_sealed': sorted(new_seals),
        'unfulfilled': sorted((pending_cups | set(blocked)) - set(final_delivery)),
        'blocked': sorted(blocked),
        'hose': hose_out,
        'units': {cup: charges for cup, charges in units_out.items() if charges},
        'stock': stock_out,
        'pushes': sum(1 for action in actions if action['op'] == 'push'),
        'packets': packets_by_cup,
        'start': snapshot,
        'orders': [{'cup': order['cup'], 'units': order['units']} for order in orders],
    }


# -- execution --------------------------------------------------------------


def _same_state(before, now):
    def clean(units):
        return {cup: {material: count for material, count in charges.items() if count}
                for cup, charges in units.items() if any(charges.values())}
    return (before['hose'] == now['hose'] and clean(before['units']) == clean(now['units'])
            and {k: v for k, v in before['stock'].items() if v} ==
            {k: v for k, v in now['stock'].items() if v}
            and before['sealed'] == now['sealed'])


def execute_filling(filler, plan):
    """Apply a plan strictly through ``Filler.push`` and ``Filler.seal``.

    No cup is cleared and no physical state is rewritten directly.  Execution
    refuses a plan whose physical starting point has changed since planning,
    and verifies the resulting hose, cups and shelf against the plan.
    """
    require(isinstance(plan, dict) and isinstance(plan.get('actions'), list),
            'filler_invalid_plan')
    now = filler.snapshot()
    require('start' in plan and _same_state(plan['start'], now), 'filler_plan_stale')
    packets = plan.get('packets', {})
    applied = []
    receipts = {}

    for action in plan['actions']:
        require(isinstance(action, dict), 'filler_invalid_plan')
        if action.get('op') == 'push':
            result = filler.push(action['material'], action['cup'])
        elif action.get('op') == 'seal':
            cup = text(action['cup'])
            require(cup in packets, 'filler_missing_packet', cup=cup)
            result = filler.seal(packets[cup])
        else:
            raise Refused('filler_invalid_plan_action')
        applied.append({'op': action['op'], **result})
    for cup in plan.get('sealed', []):
        record = filler.seal_record(cup)
        if record is not None:
            receipts[cup] = record
    final = filler.snapshot()
    require(final['hose'] == plan.get('hose', final['hose'])
            and final['units'] == plan.get('units', final['units'])
            and final['stock'] == plan.get('stock', final['stock'])
            and set(plan.get('sealed', [])) <= set(final['sealed']),
            'filler_execution_diverged')
    return {'actions': applied, 'sealed': receipts, 'hose': final['hose'],
            'stock': final['stock'], 'units': final['units']}


# Convenient module-level names mirroring the class methods.
plan = plan_filling
execute = execute_filling
