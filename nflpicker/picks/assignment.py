"""The assignment problem, solved without importing scipy.

The survivor planner needs one thing from scipy: ``linear_sum_assignment`` on
a matrix of at most eighteen weeks by thirty-two teams. Getting it meant
importing ``scipy.optimize`` -- a quarter of a second and forty-five megabytes,
plus numpy for the matrix -- into the process that serves the page, the first
time anybody looked at a week other than the current one. On a machine with
little memory that one import was most of what the app weighed.

This is the same algorithm scipy runs, not a different one that reaches the
same total: the shortest augmenting path method of Crouse (2016), ported from
``scipy/optimize/rectangular_lsap/rectangular_lsap.cpp`` step for step,
including the two details that decide *which* optimal assignment comes back
when several tie --

* the columns still to be scanned are held in reverse order, and
* between equally short paths, one that ends in an unassigned column wins.

That matters here because ties are real: two teams with the same win
probability in the same week cost the same, and a planner that broke the tie
differently would show a different pick for the same inputs. The test suite
checks this port against scipy on thousands of matrices built to tie.

Pure Python is fast enough at this size. A plan is about thirty solves of a
matrix this small; that is a few milliseconds, against an import that took
hundreds.
"""

from __future__ import annotations

INF = float("inf")


def linear_sum_assignment(cost: list[list[float]]) -> tuple[list[int], list[int]]:
    """Minimum-cost assignment of every row to a distinct column.

    ``cost`` is a list of equal-length rows with no more rows than columns --
    the planner refuses a horizon longer than the teams left before it gets
    here. Returns ``(rows, cols)`` as scipy does: ``rows`` is ``0..n-1`` and
    ``cols[i]`` is the column given to row ``i``.
    """
    nr = len(cost)
    nc = len(cost[0]) if nr else 0
    if nr == 0 or nc == 0:
        return [], []
    if nr > nc:
        raise ValueError("more rows than columns; shorten the horizon first")

    u = [0.0] * nr
    v = [0.0] * nc
    shortest = [INF] * nc
    path = [-1] * nc
    col4row = [-1] * nr
    row4col = [-1] * nc

    for cur_row in range(nr):
        # ---- find the shortest augmenting path from cur_row
        min_val = 0.0
        # Reverse order, as scipy fills it: this is what makes the solution of
        # a constant matrix the identity rather than its mirror image.
        remaining = list(range(nc - 1, -1, -1))
        num_remaining = nc
        in_row = [False] * nr           # SR
        in_col = [False] * nc           # SC
        for j in range(nc):
            shortest[j] = INF

        sink = -1
        i = cur_row
        while sink == -1:
            index = -1
            lowest = INF
            in_row[i] = True
            row_i = cost[i]
            u_i = u[i]
            for it in range(num_remaining):
                j = remaining[it]
                r = min_val + row_i[j] - u_i - v[j]
                if r < shortest[j]:
                    path[j] = i
                    shortest[j] = r
                # Among equally short paths, prefer one that reaches a column
                # nobody holds yet.
                s = shortest[j]
                if s < lowest or (s == lowest and row4col[j] == -1):
                    lowest = s
                    index = it
            min_val = lowest
            if min_val == INF:
                raise ValueError("cost matrix is infeasible")
            j = remaining[index]
            if row4col[j] == -1:
                sink = j
            else:
                i = row4col[j]
            in_col[j] = True
            num_remaining -= 1
            remaining[index] = remaining[num_remaining]

        # ---- update the dual variables
        u[cur_row] += min_val
        for r_ in range(nr):
            if in_row[r_] and r_ != cur_row:
                u[r_] += min_val - shortest[col4row[r_]]
        for j in range(nc):
            if in_col[j]:
                v[j] -= min_val - shortest[j]

        # ---- augment along the path back from the sink
        j = sink
        while True:
            i = path[j]
            row4col[j] = i
            col4row[i], j = j, col4row[i]
            if i == cur_row:
                break

    return list(range(nr)), col4row
