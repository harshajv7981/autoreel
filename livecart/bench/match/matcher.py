"""Which exact product is in this crop (blueprint 3.5 and the P(correct) and margin gates of 3.6).

The catalog holds a few pictures of each product as SigLIP2 vectors, and the closest product
wins. The blueprint has DINO re-rank them; on two separate sets of photos that made it worse
(docs/livecart-p2-matching.md). A match is only given when the calibrated chance of being
right reaches tau and the best product beats the next one by a clear margin; otherwise the
answer is None. Text read off the item comes first: a product name settles which product it is,
and a brand rules out every other brand's. A vision model's answer to "are these the same
product?" (verify.py) then counts towards the chance. Not here yet: priors and voting.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from .text import models_shown, shows

TAU = 0.95
MIN_MARGIN = 0.04


@dataclass
class Catalog:
    skus: np.ndarray     # product id of each catalog picture
    classes: np.ndarray  # its product class
    v: np.ndarray        # pictures x dim, each row of length 1
    names: dict[str, list[str]] = field(default_factory=dict)  # product id -> [brand, model]


@dataclass
class Candidate:
    sku: str
    score: float   # best cosine over the product's pictures
    margin: float  # score minus the next best product's
    ocr: float = 0.0  # 1 if its model name was read on the item, 0.5 if only its brand was
    photo: int = -1   # the product's catalog picture closest to the item
    same: float = 0.5  # the vision model's chance that the item and that picture are one product

    @property
    def features(self) -> list[float]:
        v = min(max(self.same, 0.001), 0.999)
        return [self.score, self.margin, self.ocr, float(np.log(v / (1 - v)))]


def rank(cat: Catalog, cls: str, v: np.ndarray, without: str | None = None,
         text: list[str] = ()) -> Candidate | None:
    """The best product of this class, or None if none can be right. `without` hides one product;
    `text` is the lines read off the item."""
    rows = np.flatnonzero((cat.classes == cls) & (cat.skus != without))
    if not len(rows):
        return None
    skus, of = np.unique(cat.skus[rows], return_inverse=True)
    score = np.full(len(skus), -1.0)
    np.maximum.at(score, of, cat.v[rows] @ v)
    order = np.argsort(-score, kind="stable")
    fits, ocr = order, 0.0
    if text and cat.names:
        # Brands are known even for products the catalog lacks; a hidden product's model name is not.
        brands = {b for b in {b for b, _ in cat.names.values()} if shows(text, b)}
        models = models_shown(text, {cat.names[k][1] for k in skus})
        if models:
            fits, ocr = np.array([k for k in order if cat.names[skus[k]][1] in models]), 1.0
        elif brands:
            fits, ocr = np.array([k for k in order if cat.names[skus[k]][0] in brands]), 0.5
        if not len(fits):
            return None
    best = fits[0]
    # The closest rival the text allows, or if it allows none, the closest of all. A lone
    # product has no rival to beat, so its margin is 0 and the gate refuses it.
    rivals = [k for k in fits if k != best] or [k for k in order if k != best]
    margin = float(score[best] - score[rivals[0]]) if rivals else 0.0
    if ocr == 1 and len(fits) == 1:
        margin = max(margin, MIN_MARGIN)  # its name was read, so a lookalike is no doubt
    mine = rows[of == best]
    return Candidate(str(skus[best]), float(score[best]), margin, ocr, int(mine[np.argmax(cat.v[mine] @ v)]))


class Calibrator:
    """Logistic regression from a candidate's features to P(correct).

    shortcut: one fit for every class and no temperature step; fit both per class, on
    separate data, once each class has a few hundred labelled crops.
    """

    def __init__(self, features, correct, ridge: float = 1.0):
        x, y = np.asarray(features, float), np.asarray(correct, float)
        if len(x) == 0 or y.min() == y.max():
            raise ValueError("calibration needs both right and wrong matches")
        self.mean, self.std = x.mean(0), x.std(0) + 1e-9
        x = self._scaled(x)
        self.beta = np.zeros(x.shape[1])
        penalty = np.diag([0.0] + [ridge] * (x.shape[1] - 1))
        for _ in range(50):  # Newton's method
            p = self._sigmoid(x @ self.beta)
            step = np.linalg.solve((x.T * (p * (1 - p) + 1e-9)) @ x + penalty,
                                   x.T @ (y - p) - penalty @ self.beta)
            self.beta += step
            if np.abs(step).max() < 1e-8:
                break

    def _scaled(self, x: np.ndarray) -> np.ndarray:
        return np.c_[np.ones(len(x)), (x - self.mean) / self.std]

    @staticmethod
    def _sigmoid(z: np.ndarray) -> np.ndarray:
        return 1 / (1 + np.exp(-np.clip(z, -30, 30)))

    def p(self, features) -> np.ndarray:
        return self._sigmoid(self._scaled(np.atleast_2d(np.asarray(features, float))) @ self.beta)


def accept(p, margin, tau: float = TAU):
    return (np.asarray(p) >= tau) & (np.asarray(margin) >= MIN_MARGIN)


def resolve(cat: Catalog, cal: Calibrator, cls: str, v: np.ndarray, tau: float = TAU,
            text: list[str] = (), check: Callable[[int], float] | None = None) -> str | None:
    """The product's id, or None when it isn't sure enough to name one. `check` compares the item
    with one catalog picture and gives the chance they are the same product.

    shortcut: only the best candidate is checked, so a "no" can refuse it but not pick the next;
    check the blueprint's top 3 once the vision model is right often enough to choose.
    """
    best = rank(cat, cls, v, text=text)
    if best and check and best.margin >= MIN_MARGIN:  # else it is refused whatever the check says
        best.same = check(best.photo)
    return best.sku if best and accept(cal.p(best.features)[0], best.margin, tau) else None
