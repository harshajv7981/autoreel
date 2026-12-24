"""Product matching on made-up vectors: the right product, lookalikes, absent products and honest odds."""
import numpy as np
import pytest

from livecart.bench.match.matcher import MIN_MARGIN, Calibrator, Catalog, rank, resolve
from livecart.bench.match.measure import ask, ece, measure, split
from livecart.bench.match.text import models_shown, shows
from livecart.bench.match.verify import chance

DIM = 64


def unit(x):
    return x / np.linalg.norm(x, axis=-1, keepdims=True)


def world(products=30, shots=14, noise=0.09, seed=0, twins=True):
    """Photos of products in three classes; as twins, products 0 and 1 are close to identical."""
    rng = np.random.default_rng(seed)
    true = unit(rng.normal(size=(products, DIM)))
    if twins:
        true[1] = unit(true[0] + 0.02 * rng.normal(size=DIM))
    photos, rows = [], []
    for k in range(products):
        for n in range(shots):
            photos.append({"sku_id": f"p{k}", "class": f"c{k % 3 if k > 1 else 0}", "author": f"a{k}-{n // 2}",
                           "file": f"{k}-{n}.jpg"})
            rows.append(unit(true[k] + noise * rng.normal(size=DIM)))
    return photos, np.array(rows)


def catalog(photos, v):
    return Catalog(np.array([p["sku_id"] for p in photos]), np.array([p["class"] for p in photos]), v, v)


def test_rank_finds_the_product_within_its_class():
    photos, v = world()
    cat = catalog(photos, v)
    q = unit(v[5 * 14] + 0.01)
    best = rank(cat, "c2", q, q)
    assert best.sku == "p5" and best.margin > MIN_MARGIN
    assert rank(cat, "c1", q, q).sku != "p5"           # only looks inside the class
    assert rank(cat, "c2", q, q, without="p5").sku != "p5"
    assert rank(cat, "nothing", q, q) is None


def test_a_lone_product_and_a_lookalike_have_no_margin():
    photos, v = world()
    lone = catalog(photos[70:84], v[70:84])
    assert rank(lone, "c2", v[70], v[70]).margin == 0
    pair = catalog(photos[:28], v[:28])
    assert abs(rank(pair, "c0", unit(v[0] + v[20]), unit(v[0] + v[20])).margin) < MIN_MARGIN


def test_calibrator_gives_honest_odds_and_refuses_one_sided_data():
    rng = np.random.default_rng(1)
    x = rng.normal(size=(4000, 3))
    y = rng.random(4000) < 1 / (1 + np.exp(-(1 + 2 * x[:, 0])))
    p = Calibrator(x[:2000], y[:2000]).p(x[2000:])
    assert ece(p, y[2000:]) < 0.04
    with pytest.raises(ValueError):
        Calibrator(x, np.ones(4000))


def test_resolve_names_only_what_it_is_sure_of():
    photos, v = world()
    cat = catalog(photos, v)
    x = [rank(cat, p["class"], q, q, without=w) for p, q in zip(photos, v, strict=True) for w in (None, p["sku_id"])]
    cal = Calibrator([c.features for c in x], [n % 2 == 0 for n in range(len(x))])
    assert resolve(cat, cal, "c2", v[70], v[70]) == "p5"
    stranger = unit(np.random.default_rng(9).normal(size=DIM))
    assert resolve(cat, cal, "c2", stranger, stranger) is None


def test_split_keeps_photographers_apart():
    photos, _ = world()
    in_cat = split(photos)
    for k in range(30):
        mine = [i for i, p in enumerate(photos) if p["sku_id"] == f"p{k}"]
        asked = {photos[i]["author"] for i in mine if not in_cat[i]}
        assert asked and not asked & {photos[i]["author"] for i in mine if in_cat[i]}


def test_measure_names_distinct_products_and_never_an_absent_one():
    photos, v = world(twins=False)
    r = measure(photos, v, v)
    assert r["questions"] == 300 and r["catalog_photos"] == 120
    assert r["top1"] == 1 and r["precision"] == 1 and r["coverage"] > 0.95 and r["named_when_absent"] == 0


def test_measure_reports_a_twin_standing_in_for_a_missing_product():
    photos, v = world()
    r = measure(photos, v, v)
    wrong = [*r["wrong_top1"], *r["wrong_named"], *r["wrong_named_absent"]]
    assert r["wrong_named_absent"] and all({"p0", "p1"} == set(pair.split(" -> ")) for pair in wrong)
    assert r["named_wrong"] == sum(r["wrong_named"].values()) + r["named_when_absent"]


def test_text_forgives_a_misread_letter_but_never_a_digit():
    assert shows(["VINTENDO"], "Nintendo") and shows(["Wiiu"], "Wii U") and shows(["by RAZER, 2017"], "Razer")
    assert not shows(["DUALSHOCK 3"], "DualShock 2") and not shows(["MDR-7508"], "MDR-7506")
    assert not shows(["DUALSHOCK 3"], "DualShock") and shows(["Wireless DUALSHOCK"], "DualShock")
    assert not shows(["G15"], "G5") and not shows(["ONY"], "Sony") and not shows([], "Sony")
    assert models_shown(["AirPods Pro"], {"AirPods", "AirPods Pro", "AirPods Max"}) == {"AirPods Pro"}


def test_text_picks_between_lookalikes_and_rules_out_other_brands():
    photos, v = world()
    cat = catalog(photos, v)
    c0 = {p["sku_id"] for p in photos if p["class"] == "c0"}
    cat.names = {k: ["Zenith", f"Comet {k[1:]}"] for k in sorted(c0)}
    cat.names |= {"p0": ["Acme", "Rover 0"], "p1": ["Acme", "Rover 1"], "elsewhere": ["Orbit", "Lander"]}
    a, b = v[0], v[14]  # near-identical products 0 and 1
    between = unit(a + b)
    for q in (a, b):
        for n in (0, 1):
            best = rank(cat, "c0", q, q, text=[f"ROVER {n}"])
            assert best.sku == f"p{n}" and best.ocr == 1 and best.margin >= MIN_MARGIN
    assert rank(cat, "c0", a, a, text=["ZENITH"]).sku not in ("p0", "p1")
    assert rank(cat, "c0", a, a, text=["ACME"]).ocr == 0.5
    assert abs(rank(cat, "c0", between, between, text=["ACME"]).margin) < MIN_MARGIN  # a brand alone can't split twins
    assert rank(cat, "c0", a, a, text=["ORBIT"]) is None                   # a brand with nothing here
    assert rank(cat, "c0", a, a, text=["START"]) == rank(cat, "c0", a, a)  # other text changes nothing


def test_chance_is_the_share_of_yes_and_refuses_other_answers():
    def top(**p):
        return [{"token": k.replace("_", " "), "logprob": float(np.log(v))} for k, v in p.items()]
    assert chance(top(Y=0.5, _y=0.1, N=0.2)) == pytest.approx(0.75)
    with pytest.raises(ValueError):
        chance(top(Based=0.7, N=0.2))


def test_the_vision_check_stops_a_twin_standing_in_for_a_missing_product():
    photos, v = world()
    of = {p["file"]: p["sku_id"] for p in photos}
    _, rows, _ = ask(photos, v, v)
    same = {r[3]: 0.95 if of[r[3].split("|")[0]] == of[r[3].split("|")[1]] else 0.05 for r in rows}
    before, after = measure(photos, v, v), measure(photos, v, v, same=same)
    assert before["named_when_absent"] > 0 and after["named_when_absent"] == 0
    assert after["coverage"] >= before["coverage"]


def test_resolve_checks_the_closest_catalog_picture_of_its_pick():
    photos, v = world(twins=False)
    cat = catalog(photos, v)
    seen = []
    x = [[1, 1, 1, 0, 3], [1, 1, 1, 0, -3]] * 50
    cal = Calibrator(x, [True, False] * 50, ridge=0.01)
    for says, want in ((0.99, "p5"), (0.01, None)):
        assert resolve(cat, cal, "c2", v[73], v[73], check=lambda k, says=says: seen.append(k) or says) == want
    assert seen == [73, 73]
