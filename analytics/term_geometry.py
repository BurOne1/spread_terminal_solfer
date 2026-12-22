"""Геометрия срезанных функций принадлежности и их общей огибающей."""
from functools import cached_property

import numpy as np


class TermGeometry:
    def __init__(self, curves, extreme):
        self.bound = extreme * 1.5
        self.knots = np.unique([-self.bound, self.bound, *(x for xs, _ in curves for x in xs)])
        self.heights = np.stack([np.interp(self.knots, xs, ys) for xs, ys in curves], axis=1)
        self.segments = []
        for left, right, low, high in zip(self.knots[:-1], self.knots[1:], self.heights[:-1], self.heights[1:]):
            active = (low > 0) | (high > 0)
            start = low[active]
            slope = high[active] - start
            first, second = np.triu_indices(len(start), k=1)
            minus = slope[first] - slope[second]
            different = minus != 0
            crossings = (start[second] - start[first])[different] / minus[different]
            self.segments.append((left, right - left, active, start, slope, crossings))

    @cached_property
    def score_scale(self):
        extreme = np.zeros((1, self.heights.shape[1]))
        extreme[0, -1] = 1
        return float(self.centroid(extreme)[0])

    def pieces(self, weights):
        """Вершины max_i min(μ_i(x), h_i) на каждом линейном участке."""
        for left, width, active, start, slope, crossings in self.segments:
            caps = weights[:, active]
            inclines = slope != 0
            # Излом возникает в точке пересечения двух наклонов или наклона и любого плато.
            intersections = (caps[:, :, None] - start[inclines]) / slope[inclines]
            fixed = np.broadcast_to(np.r_[0, 1, crossings], (len(weights), 2 + len(crossings)))
            targets = intersections.reshape(len(weights), intersections.shape[1] * intersections.shape[2])
            unit = np.sort(np.clip(np.column_stack((fixed, targets)), 0, 1), axis=1)
            y = np.minimum(caps[:, None, :], start + unit[..., None] * slope).max(axis=-1)
            yield left + unit * width, y

    def outline(self, weights):
        pieces = list(self.pieces(np.asarray(weights)[None, :]))
        return tuple(np.concatenate(parts, axis=1)[0] for parts in zip(*pieces))

    def centroid(self, weights):
        area = np.zeros(len(weights))
        moment = np.zeros(len(weights))
        for x, y in self.pieces(weights):
            widths = np.diff(x, axis=1)
            left_y, right_y = y[:, :-1], y[:, 1:]
            areas = widths * (left_y + right_y) / 2
            area += areas.sum(axis=1)
            moment += (x[:, :-1] * areas + widths ** 2 * (left_y + 2 * right_y) / 6).sum(axis=1)
        return np.divide(moment, area, out=np.full_like(area, np.nan), where=area > 0)
