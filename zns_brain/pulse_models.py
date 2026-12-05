"""Running the exported Pulse models with nothing but the Python standard library (no scikit-learn, no numpy).
This file is self-contained on purpose: the make step (python -m pulse_analysis.export_models --engine ...) copies it
next to the engine as pulse_models.py, together with the model files. Format: docs/ZOMBITA_PULSE_TRAINING.md
"Models for the engine".

    import pulse_models                                   # or: from pulse_analysis import runtime as pulse_models
    models = pulse_models.load_dir("models")              # {name: model} from pulse_*.json
    choice, shares = models["fight_end"].predict({"hp": 70, "z10": 6, "wpn": "Base.Axe", "out": True})
    risk = models["fight_hurt"].prob(sit)                 # 0..1: how likely starting this fight ends hurt
    rooms = models["search"].order_rooms(["bedroom", "kitchen", "bathroom"])

Inputs are the names of the situation snapshot ("sit", docs/ZOMBITA_PULSE_FORMATS.md section 9): numbers as numbers,
words as words (wpn "Base.Axe", r "kitchen", inj "bite", out True). A missing or unknown value is fine: the tree
sends it the way it learned missing values go.
"""
import json
import logging
import os

FORMAT = "zns_pulse_model"
VERSION = 1
log = logging.getLogger("zns_brain.pulse")


# what kind of building a set of room names is (pulse_analysis/places.py uses the same rules): the first rule any
# room matches; a word of 3 letters or less must be the whole room name ("bar" is not "barn"); no rooms = "unknown"
BUILDING_RULES = [
    ("police", ("police", "jail", "prison", "armory", "armoury")),
    ("military", ("military", "army")),
    ("medical", ("hospital", "clinic", "medical", "medclinic", "dentist")),
    ("pharmacy", ("pharmacy",)),
    ("gas_station", ("gasstore", "gasstation", "gas")),
    ("food_service", ("restaurant", "diner", "cafe", "bar", "pizza", "burger", "fastfood", "bakery", "icecream",
                      "spiffo", "donut", "jayschicken", "kitchen_crepe")),
    ("shop", ("store", "shop", "grocery", "market", "mall", "liquor", "hardware", "clothes", "pawn", "gun",
              "boutique", "zippee")),
    ("industrial", ("warehouse", "factory", "mechanic", "storageunit", "garagestorage", "plant", "construction")),
    ("office", ("office", "bank", "lobby", "cityhall")),
    ("school", ("classroom", "school", "library", "gym")),
    ("church", ("church", "chapel")),
    ("house", ("bedroom", "livingroom", "bathroom", "kitchen", "laundry", "diningroom", "hall", "garage",
               "closet", "storage")),
]


def building_kind(rooms):
    names = [str(r).lower() for r in rooms if r]
    for kind, words in BUILDING_RULES:
        for n in names:
            for w in words:
                if (len(w) <= 3 and n == w) or (len(w) > 3 and w in n):
                    return kind
    return "unknown"


class Tree:
    """A binary decision tree: f (feature index, -1 = leaf), t (threshold), l / r (children), m (1 = missing goes
    left), v (leaf value: class shares or a number)."""

    def __init__(self, d):
        self.f, self.t, self.l, self.r = d["f"], d["t"], d["l"], d["r"]
        self.m = d.get("m") or [0] * len(self.f)
        self.v = d["v"]

    def leaf(self, x):
        n = 0
        f, t, l, r, m = self.f, self.t, self.l, self.r, self.m
        while f[n] >= 0:
            val = x[f[n]]
            if val is None:
                n = l[n] if m[n] else r[n]
            else:
                n = l[n] if val <= t[n] else r[n]
        return self.v[n]


class Model:
    def __init__(self, d):
        if d.get("format") != FORMAT or d.get("version") != VERSION:
            raise ValueError("not a %s v%d model" % (FORMAT, VERSION))
        self.name = d.get("name")
        self.kind = d.get("kind")
        self.info = d
        self.inputs = d.get("inputs") or []
        self.codes = d.get("codes") or {}
        self.classes = d.get("classes") or []
        self.tree = Tree(d["tree"]) if "tree" in d else None
        # word inputs with many words (the loot model's container and room, 11-16): the tree also reads
        # "<input>~<choice>" = the share of that choice among players' rows with this word (unknown word = missing)
        self.encode = d.get("encode") or {}

    def row(self, features):
        """the situation -> the tree's numbers (None = missing)"""
        x = []
        for name in self.inputs:
            if "~" in name:
                base, choice = name.split("~", 1)
                v = features.get(base)
                table = (self.encode.get(base) or {}).get(choice) or {}
                x.append(None if v is None or v == "" else table.get(str(v)))
                continue
            v = features.get(name)
            words = self.codes.get(name)
            if v is None or v == "":
                x.append(None)
            elif words is not None:
                if isinstance(v, bool):
                    v = "true" if v else "false"
                key = str(v)
                code = words.get(key)
                if code is None and key.lower() in ("true", "false"):      # files made before 11-14 said "True"
                    code = words.get(key.lower(), words.get(key.capitalize()))
                x.append(code)
            elif isinstance(v, bool):
                x.append(1.0 if v else 0.0)
            else:
                try:
                    x.append(float(v))
                except (TypeError, ValueError):
                    x.append(None)
        return x


class Classifier(Model):
    def __init__(self, d):
        Model.__init__(self, d)
        self.prior = d.get("prior") or []
        self.prior_w = d.get("prior_w") or 0.0

    def predict(self, features, prior_w=None):
        """(the most likely choice, {choice: share}) for this situation. The tree was trained balanced (rare choices
        count as much as common ones), so on its own it says rare choices too often; prior_w adds back players' own
        choice mix (shares x prior ** w). None = the file's prior_w (picked on held-out players); 0 = the plain tree."""
        shares = list(self.tree.leaf(self.row(features)))
        w = self.prior_w if prior_w is None else prior_w
        if w and len(self.prior) == len(shares):
            shares = [s * (p ** w) for s, p in zip(shares, self.prior)]
            tot = sum(shares) or 1.0
            shares = [s / tot for s in shares]
        out = dict(zip(self.classes, shares))
        best = max(out.items(), key=lambda kv: kv[1])[0] if out else None
        return best, out


class Risk(Model):
    def prob(self, features):
        """0..1"""
        p = self.tree.leaf(self.row(features))
        return max(0.0, min(1.0, float(p)))


class Order(Model):
    """Which room and which container players look into first (lower rank = earlier)."""

    def __init__(self, d):
        Model.__init__(self, d)
        self.rooms = d.get("rooms") or {}
        self.containers = d.get("containers") or {}

    def order_rooms(self, rooms):
        unknown = 0.5
        return sorted(rooms, key=lambda r: (self.rooms.get(r, {}).get("rank", unknown),
                                            -self.rooms.get(r, {}).get("first", 0.0)))

    def order_containers(self, containers):
        def key(c):
            info = self.containers.get(c, {})
            return (-info.get("take", 0.0), info.get("rank", 0.5))
        return sorted(containers, key=key)


KINDS = {"classifier": Classifier, "risk": Risk, "order": Order}


def load_dict(d):
    """a model from its parsed JSON"""
    return KINDS.get(d.get("kind"), Model)(d)


def load(path):
    with open(path, encoding="utf-8") as f:
        return load_dict(json.load(f))


def load_dir(folder):
    """every pulse_*.json in the folder, by model name. Never raises: a missing folder gives {}, a bad, unknown or
    newer-format file is skipped with one log line and the others still load."""
    out = {}
    try:
        names = sorted(os.listdir(folder)) if folder and os.path.isdir(folder) else []
    except OSError as e:
        log.warning("pulse models: can't list %s (%s)", folder, e)
        return out
    for name in names:
        if not (name.startswith("pulse_") and name.endswith(".json")):
            continue
        try:
            m = load(os.path.join(folder, name))
            if m.kind not in KINDS or not m.name:
                raise ValueError("unknown kind %r" % m.kind)
            out[m.name] = m
        except Exception as e:      # a bad file must never stop the engine
            log.warning("pulse models: skipped %s (%s)", name, e)
    return out
