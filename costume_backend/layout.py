"""Grid geometry, pattern-phase math and the joint layout solver.

Phase model
-----------
A roll repeats its print with horizontal period ``rx`` and vertical period
``ry`` and a registered starting phase ``(px0, py0)``.  The phase signature of
grid cell ``(x, y)`` on that roll is::

    sig = (rx, ry, (x + px0) % rx, (y + py0) % ry)

Two seam anchors that are joined "in the same order" must carry *equal*
signatures -- equal periods and equal residues -- on every corresponding
anchor, not just at one corner.  Because every anchor of a piece is checked, a
placement that only happens to line up one corner is rejected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

DEGREES = (0, 90, 180, 270)


class LayoutError(ValueError):
    pass


# ---------------------------------------------------------------- geometry

def normalize_cells(cells: Iterable[Iterable[int]]) -> list[tuple[int, int]]:
    pts = [(int(x), int(y)) for x, y in cells]
    if not pts:
        raise LayoutError("裁片占用格不能为空")
    min_x = min(x for x, _ in pts)
    min_y = min(y for _, y in pts)
    norm = sorted({(x - min_x, y - min_y) for x, y in pts})
    return norm


def piece_bounds(cells: list[tuple[int, int]]) -> tuple[int, int]:
    return max(x for x, _ in cells) + 1, max(y for _, y in cells) + 1


def transform_xy(x: int, y: int, w: int, h: int, deg: int, mirror: bool = False) -> tuple[int, int]:
    """Map one integer lattice coordinate through mirror + rotation.

    ``w``/``h`` are the original cell-grid counts.  Rotations are clockwise in
    grid coordinates (y grows downward); the convention only has to be
    self-consistent between cells and anchors.
    """
    if mirror:
        x = w - 1 - x
    if deg == 0:
        return x, y
    if deg == 90:
        return h - 1 - y, x
    if deg == 180:
        return w - 1 - x, h - 1 - y
    if deg == 270:
        return y, w - 1 - x
    raise LayoutError(f"不支持的朝向角度: {deg}")


def transform_cells(cells: list[tuple[int, int]], deg: int, mirror: bool = False
                    ) -> list[tuple[int, int]]:
    w, h = piece_bounds(cells)
    out = [transform_xy(x, y, w, h, deg, mirror) for x, y in cells]
    # Re-normalise defensively (rotation maps the box onto origin already).
    min_x = min(x for x, _ in out)
    min_y = min(y for _, y in out)
    return sorted({(x - min_x, y - min_y) for x, y in out})


def phase_sig(roll: dict[str, Any], x: int, y: int) -> tuple[int, int, int, int]:
    rx = int(roll["repeat_x"])
    ry = int(roll["repeat_y"])
    return (
        rx,
        ry,
        (int(x) + int(roll["phase_x"])) % rx,
        (int(y) + int(roll["phase_y"])) % ry,
    )


def sig_key(seam: str, seq: int) -> str:
    return f"{seam}#{seq}"


def sig_to_list(sig: tuple[int, int, int, int]) -> list[int]:
    return [int(v) for v in sig]


def sig_from_list(value: Any) -> tuple[int, int, int, int]:
    return tuple(int(v) for v in value)  # type: ignore[return-value]


# ---------------------------------------------------------------- roll context

@dataclass
class RollContext:
    roll: dict[str, Any]
    blocked: set[tuple[int, int]]          # defects + short cuts + outside region
    occupied: set[tuple[int, int]]         # cells held by live placements

    @property
    def id(self) -> int:
        return int(self.roll["id"])

    @property
    def code(self) -> str:
        return self.roll["code"]

    @property
    def available(self) -> set[tuple[int, int]]:
        w, h = int(self.roll["width"]), int(self.roll["length"])
        return {(x, y) for x in range(w) for y in range(h)} - self.blocked - self.occupied

    def is_free(self, x: int, y: int) -> bool:
        return (x, y) not in self.blocked and (x, y) not in self.occupied

    def in_region(self, x: int, y: int) -> bool:
        for x0, y0, x1, y1 in self.roll["region_rects"]:
            if x0 <= x < x1 and y0 <= y < y1:
                return True
        return False


def build_roll_context(roll: dict[str, Any], blocked_rows: set[tuple[int, int]],
                       occupancy_rows: set[tuple[int, int]]) -> RollContext:
    w, h = int(roll["width"]), int(roll["length"])
    region = roll.get("region_rects") or [[0, 0, w, h]]
    roll = dict(roll)
    roll["region_rects"] = [tuple(map(int, r)) for r in region]
    blocked: set[tuple[int, int]] = set()
    for x in range(w):
        for y in range(h):
            if not any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in roll["region_rects"]):
                blocked.add((x, y))
    blocked |= {(int(x), int(y)) for x, y in blocked_rows}
    occupied = {(int(x), int(y)) for x, y in occupancy_rows}
    return RollContext(roll=roll, blocked=blocked, occupied=occupied)


# ---------------------------------------------------------------- candidates

@dataclass
class Candidate:
    item_id: int
    piece_id: int
    roll_id: int
    roll_code: str
    orientation: int
    mirror: bool
    ox: int
    oy: int
    cells: list[tuple[int, int]]
    sigs: dict[str, tuple[int, int, int, int]]
    anchor_points: dict[str, tuple[int, int]] = field(default_factory=dict)

    def sig_json(self) -> dict[str, list[int]]:
        return {k: sig_to_list(v) for k, v in sorted(self.sigs.items())}

    def placement_dict(self) -> dict[str, Any]:
        return {
            "roll_id": self.roll_id,
            "roll_code": self.roll_code,
            "orientation": self.orientation,
            "mirror": int(self.mirror),
            "ox": self.ox,
            "oy": self.oy,
            "cells": [[x, y] for x, y in self.cells],
            "anchor_sigs": self.sig_json(),
        }


def piece_transforms(piece: dict[str, Any]) -> list[dict[str, Any]]:
    """All allowed (orientation, mirror=False) transforms of a registered piece."""
    cells = normalize_cells(piece["cells"])
    w, h = piece_bounds(cells)
    degs = [int(d) for d in piece["orientations"]] or [0]
    degs = sorted({d % 360 for d in degs})
    anchors = piece.get("anchors") or []
    transforms: list[dict[str, Any]] = []
    for deg in degs:
        tc = transform_cells(cells, deg, mirror=False)
        tw, th = piece_bounds(tc)
        ta: dict[str, tuple[int, int]] = {}
        for a in anchors:
            key = sig_key(a["seam"], int(a["seq"]))
            ta[key] = transform_xy(int(a["x"]), int(a["y"]), w, h, deg, False)
        transforms.append({"deg": deg, "cells": tc, "w": tw, "h": th, "anchors": ta})
    return transforms


def candidates_for_item(item: dict[str, Any], piece: dict[str, Any],
                        contexts: list[RollContext]) -> list[Candidate]:
    """Enumerate every geometrically free candidate for one order item."""
    out: list[Candidate] = []
    for tr in piece_transforms(piece):
        for ctx in contexts:
            if ctx.roll.get("status") != "active":
                continue
            W, H = int(ctx.roll["width"]), int(ctx.roll["length"])
            tw, th = tr["w"], tr["h"]
            if tw > W or th > H:
                continue
            # row-major offsets: y outer, x inner for deterministic order
            for oy in range(0, H - th + 1):
                for ox in range(0, W - tw + 1):
                    placed = [(ox + x, oy + y) for x, y in tr["cells"]]
                    clash = False
                    for cx, cy in placed:
                        if (cx, cy) in ctx.blocked or (cx, cy) in ctx.occupied:
                            clash = True
                            break
                    if clash:
                        continue
                    sigs: dict[str, tuple[int, int, int, int]] = {}
                    anchor_roll: dict[str, tuple[int, int]] = {}
                    ok = True
                    for key, (ax, ay) in tr["anchors"].items():
                        rx_, ry_ = ox + ax, oy + ay
                        if not (0 <= rx_ < W and 0 <= ry_ < H):
                            ok = False
                            break
                        anchor_roll[key] = (rx_, ry_)
                        sigs[key] = phase_sig(ctx.roll, rx_, ry_)
                    if not ok:
                        continue
                    out.append(Candidate(
                        item_id=int(item["id"]), piece_id=int(piece["id"]),
                        roll_id=ctx.id, roll_code=ctx.code,
                        orientation=tr["deg"], mirror=False, ox=ox, oy=oy,
                        cells=sorted(placed), sigs=sigs, anchor_points=anchor_roll,
                    ))
    out.sort(key=lambda c: (c.roll_id, c.orientation, c.oy, c.ox))
    return out


def candidate_from_placement(item_id: int, placement: dict[str, Any]) -> Candidate:
    """Rebuild a Candidate-like view from a persisted (confirmed/planned) placement."""
    cells = normalize_cells(placement["cells"])
    sigs = {k: sig_from_list(v) for k, v in (placement.get("anchor_sigs") or {}).items()}
    return Candidate(
        item_id=item_id, piece_id=int(placement["piece_id"]),
        roll_id=int(placement["roll_id"]), roll_code=placement.get("roll_code", ""),
        orientation=int(placement["orientation"]), mirror=bool(placement.get("mirror", 0)),
        ox=int(placement["ox"]), oy=int(placement["oy"]),
        cells=cells, sigs=sigs,
    )


# ---------------------------------------------------------------- seam graph

def build_seam_groups(items: list[dict[str, Any]], pieces_by_id: dict[int, dict[str, Any]]
                      ) -> dict[str, list[dict[str, Any]]]:
    """group key (seam#seq) -> members [{item_id, piece_id, anchor}]."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        piece = pieces_by_id[int(item["piece_id"])]
        for a in piece.get("anchors") or []:
            key = sig_key(a["seam"], int(a["seq"]))
            groups.setdefault(key, []).append({
                "item_id": int(item["id"]),
                "piece_id": int(piece["id"]),
                "seam": a["seam"],
                "seq": int(a["seq"]),
                "x": int(a["x"]), "y": int(a["y"]),
            })
    return groups


def links_for_item(item_id: int, groups: dict[str, list[dict[str, Any]]]
                   ) -> list[tuple[str, list[dict[str, Any]]]]:
    links = []
    for key, members in groups.items():
        mine = [m for m in members if m["item_id"] == item_id]
        others = [m for m in members if m["item_id"] != item_id]
        if mine and others:
            links.append((key, others))
    return links


def phase_compatible(cand: Candidate, key: str, other_sig: tuple[int, int, int, int]) -> bool:
    return cand.sigs.get(key) == other_sig


# ---------------------------------------------------------------- solver

@dataclass
class PlanResult:
    assignments: dict[int, Candidate]
    search_nodes: int = 0
    failed_var: int | None = None


def solve_order(unplaced_items: list[dict[str, Any]],
                domains: dict[int, list[Candidate]],
                groups: dict[str, list[dict[str, Any]]],
                fixed: dict[int, Candidate]) -> PlanResult | None:
    """Backtracking CSP: cell disjointness + every corresponding anchor phase."""
    assigned: dict[int, Candidate] = dict(fixed)
    nodes = 0

    def compatible_with_fixed_or_chosen(cand: Candidate, item_id: int) -> bool:
        for key, others in links_for_item(item_id, groups):
            for m in others:
                mate = assigned.get(m["item_id"])
                if mate is None:
                    continue
                want = mate.sigs.get(key)
                if want is None or cand.sigs.get(key) != want:
                    return False
        return True

    def cell_disjoint(cand: Candidate) -> bool:
        # Coordinates are only comparable within the same roll.
        new_cells = {(cand.roll_id, x, y) for x, y in cand.cells}
        for other_id, other in assigned.items():
            if other_id == cand.item_id:
                continue
            other_cells = {(other.roll_id, x, y) for x, y in other.cells}
            if new_cells & other_cells:
                return False
        return True

    def pick_variable(remaining: list[int]) -> tuple[int | None, list[Candidate]]:
        best_var = None
        best_cands: list[Candidate] = []
        for vid in remaining:
            cands = [c for c in domains.get(vid, [])
                     if compatible_with_fixed_or_chosen(c, vid) and cell_disjoint(c)]
            if best_var is None or len(cands) < len(best_cands):
                best_var, best_cands = vid, cands
                if not cands:
                    return vid, []
        return best_var, best_cands

    def recurse(remaining: list[int]) -> dict[int, Candidate] | None:
        nonlocal nodes
        nodes += 1
        if not remaining:
            return dict(assigned)
        var, cands = pick_variable(remaining)
        if var is None or not cands:
            return None
        for cand in cands:
            assigned[var] = cand
            result = recurse([v for v in remaining if v != var])
            if result is not None:
                return result
            del assigned[var]
        return None

    result = recurse([int(it["id"]) for it in unplaced_items])
    if result is None:
        return None
    # Only return the newly made assignments (fixed ones are already persisted).
    new = {iid: c for iid, c in result.items() if iid not in fixed}
    return PlanResult(assignments=new, search_nodes=nodes)


# ---------------------------------------------------------------- diagnostics

def diagnose_item(item: dict[str, Any], piece: dict[str, Any],
                  contexts: list[RollContext],
                  groups: dict[str, list[dict[str, Any]]],
                  fixed: dict[int, Candidate]) -> dict[str, Any]:
    """Explain why an item cannot be placed: space vs phase vs constraints."""
    item_id = int(item["id"])
    all_cands = candidates_for_item(item, piece, contexts)
    space_candidates = all_cands  # already free-cell candidates
    phase_blocks: list[dict[str, Any]] = []

    # Required signature per anchor key, taken from already-fixed (cut or
    # still-valid planned) mates.  Every key must hold simultaneously.
    required: dict[str, tuple[int, int, int, int]] = {}
    lock_constraints: list[dict[str, Any]] = []
    for key, others in links_for_item(item_id, groups):
        for m in others:
            mate = fixed.get(m["item_id"])
            if mate is None:
                continue
            want = mate.sigs.get(key)
            if want is None:
                continue
            required[key] = want
            lock_constraints.append({
                "seam": m["seam"], "seq": m["seq"], "anchor_key": key,
                "mate_item_id": m["item_id"],
                "mate_roll_id": mate.roll_id, "mate_roll_code": mate.roll_code,
                "required_sig": sig_to_list(want),
            })
            per_roll: dict[int, int] = {}
            for c in space_candidates:
                if c.sigs.get(key) != want:
                    per_roll[c.roll_id] = per_roll.get(c.roll_id, 0) + 1
            if per_roll:
                phase_blocks.append({"anchor_key": key, "required_sig": sig_to_list(want),
                                     "candidates_phase_mismatch_by_roll": per_roll})

    def matches_all_locks(c: Candidate) -> bool:
        return all(c.sigs.get(k) == w for k, w in required.items())

    phase_matched = [c for c in space_candidates if matches_all_locks(c)]
    # Also enforce cell disjointness against fixed mates (occupancy already
    # covers their cells, but keep the CSP rule explicit for rebuilt views).
    phase_matched = [c for c in phase_matched
                     if not (set((c.roll_id, x, y) for x, y in c.cells)
                             & set((m.roll_id, x, y) for m in fixed.values()
                                   for x, y in m.cells if m.roll_id == c.roll_id))]

    roll_reports = []
    for ctx in contexts:
        if ctx.roll.get("status") != "active":
            roll_reports.append({"roll_id": ctx.id, "roll_code": ctx.code,
                                 "status": ctx.roll.get("status"),
                                 "candidate_offsets": 0,
                                 "blocked_cells": len(ctx.blocked),
                                 "occupied_cells": len(ctx.occupied)})
            continue
        total_offsets = 0
        rejected_blocked = 0
        for tr in piece_transforms(piece):
            W, H = int(ctx.roll["width"]), int(ctx.roll["length"])
            tw, th = tr["w"], tr["h"]
            if tw > W or th > H:
                rejected_blocked += max(0, (W - tw + 1) * (H - th + 1)) if tw <= W and th <= H else 0
                continue
            for oy in range(0, H - th + 1):
                for ox in range(0, W - tw + 1):
                    total_offsets += 1
                    if any((ox + x, oy + y) in ctx.blocked or (ox + x, oy + y) in ctx.occupied
                           for x, y in tr["cells"]):
                        rejected_blocked += 1
        roll_reports.append({
            "roll_id": ctx.id, "roll_code": ctx.code,
            "width": int(ctx.roll["width"]), "length": int(ctx.roll["length"]),
            "repeat_x": int(ctx.roll["repeat_x"]), "repeat_y": int(ctx.roll["repeat_y"]),
            "phase_x": int(ctx.roll["phase_x"]), "phase_y": int(ctx.roll["phase_y"]),
            "offset_positions": total_offsets,
            "positions_blocked_by_cells": rejected_blocked,
            "free_cells": int((int(ctx.roll["width"]) * int(ctx.roll["length"]))
                              - len(ctx.blocked | ctx.occupied)),
        })

    min_w = min(tr["w"] for tr in piece_transforms(piece))
    min_h = min(tr["h"] for tr in piece_transforms(piece))
    required_periods = sorted({tuple(lc["required_sig"][:2]) for lc in lock_constraints
                               if lc["required_sig"]})
    return {
        "item_id": item_id,
        "piece_code": piece["code"],
        "piece_name": piece.get("name", ""),
        "orientations": [int(d) for d in piece["orientations"]],
        "footprint_min": [min_w, min_h],
        "space_feasible_candidates": len(space_candidates),
        "phase_feasible_candidates": len(phase_matched),
        "seam_locks": lock_constraints,
        "phase_blocks": phase_blocks,
        "rolls_checked": roll_reports,
        "need_fabric": {
            "reason": ("phase_lock" if lock_constraints and not phase_matched
                       else "cell_capacity" if not space_candidates else "joint_constraint"),
            "required_repeat": [list(p) for p in required_periods],
            "min_width": min_w,
            "min_length": min_h,
            "hint": ("需要新布卷：网格至少 %dx%d（按允许朝向的最小占地），"
                     "纹样周期需与已裁锚点一致%s；起始相位可由排料偏移补偿，"
                     "但所有拼缝锚点必须同时同相。"
                     % (min_w, min_h, f"，周期 {required_periods}" if required_periods else "")),
        },
    }
