"""The price table: data in, a price or an explicit "unknown" out. Never a guess, never zero
for a model it does not know."""
import math
import tomllib
from dataclasses import dataclass
from datetime import date

SOURCES = ("table", "assumed", "zero-cost")
TOKEN_FIELDS = ("tokens_in_uncached", "tokens_cache_read", "tokens_cache_write", "tokens_out")


class PriceError(ValueError):
    """The price table cannot be used. The message says what to fix."""


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float | None
    cache_write: float | None
    source: str


@dataclass(frozen=True)
class Priced:
    cost: float | None  # None: the model has no row. Never 0.0 for an unknown model.
    known: bool
    source: str  # table | assumed | zero-cost | unknown
    model_key: str | None  # the row that priced it
    flags: tuple = ()


def _rate(row, key, where, required):
    value = row.get(key)
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise PriceError(f"{where}.{key} must be a non-negative number; got {value!r}")
    return float(value)


def _as_of(doc, where):
    raw = doc.get("as_of")
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        raise PriceError(
            f"{where}: as_of is required and must be a date (YYYY-MM-DD), the day the prices were last checked; got {raw!r}"
        ) from None


def _rows(doc, where):
    models = doc.get("models", {})
    if not isinstance(models, dict):
        raise PriceError(f"{where}: [models] must be a table")
    out = {}
    for key, row in models.items():
        at = f"{where}: models.{key}"
        if not isinstance(row, dict):
            raise PriceError(f"{at} must be a table")
        source = row.get("source", "table")
        if source not in SOURCES:
            raise PriceError(f"{at}.source must be one of {', '.join(SOURCES)}; got {source!r}")
        out[key] = Price(
            input=_rate(row, "input_per_mtok", at, True),
            output=_rate(row, "output_per_mtok", at, True),
            cache_read=_rate(row, "cache_read_per_mtok", at, False),
            cache_write=_rate(row, "cache_write_per_mtok", at, False),
            source=source,
        )
    ids = doc.get("model_ids", {})
    if not isinstance(ids, dict) or not all(isinstance(v, str) for v in ids.values()):
        raise PriceError(f"{where}: [model_ids] must map model id prefixes to model keys")
    return out, dict(ids)


class PriceTable:
    def __init__(self, doc, overlay=None, where="prices"):
        if not isinstance(doc, dict):
            raise PriceError(f"{where}: not a table")
        self.as_of = _as_of(doc, where)
        self.version = str(doc.get("version", "0"))
        self.rows, self.model_ids = _rows(doc, where)
        self.overlaid = False
        if overlay is not None:
            if not isinstance(overlay, dict):
                raise PriceError("price overlay: not a table")
            rows, ids = _rows(overlay, "price overlay")
            # The table is as old as its oldest part.
            self.as_of = min(self.as_of, _as_of(overlay, "price overlay"))
            self.version += "+" + str(overlay.get("version", "overlay"))
            self.rows.update(rows)
            self.model_ids.update(ids)
            self.overlaid = True
        if not self.rows:
            raise PriceError(f"{where}: the table has no models")
        for prefix, key in self.model_ids.items():
            if key not in self.rows:
                raise PriceError(f"{where}: model_ids.{prefix} names {key!r}, which has no price row")

    @classmethod
    def load(cls, path, overlay_path=None):
        def read(p):
            try:
                with open(p, "rb") as f:
                    return tomllib.load(f)
            except (OSError, tomllib.TOMLDecodeError) as e:
                raise PriceError(f"{p}: {e}") from None

        return cls(read(path), read(overlay_path) if overlay_path else None, where=str(path))

    @property
    def table_version(self):
        return f"{self.version}@{self.as_of.isoformat()}"

    def resolve(self, model_key=None, model_id=None):
        """The row key for a call, or None. The key wins; else the longest matching id prefix."""
        if isinstance(model_key, str) and model_key in self.rows:
            return model_key
        if isinstance(model_id, str) and model_id:
            if model_id in self.rows:
                return model_id
            best = max((p for p in self.model_ids if model_id.startswith(p)), key=len, default=None)
            if best is not None:
                return self.model_ids[best]
        return None

    def price(self, model_key=None, model_id=None, tokens=None):
        """List-price cost of one call. `tokens` maps TOKEN_FIELDS to counts."""
        key = self.resolve(model_key, model_id)
        if key is None:
            return Priced(cost=None, known=False, source="unknown", model_key=None, flags=("unknown_model",))
        p = self.rows[key]
        tokens = tokens or {}
        flags = []
        rates = {"tokens_in_uncached": p.input, "tokens_out": p.output}
        for field, rate in (("tokens_cache_read", p.cache_read), ("tokens_cache_write", p.cache_write)):
            if rate is None:
                # No cache rate in the row: charge the full input rate (never less) and say so.
                rate = p.input
                if tokens.get(field):
                    flags.append("cache_price_assumed")
            rates[field] = rate
        cost = sum(int(tokens.get(f) or 0) * rates[f] for f in TOKEN_FIELDS) / 1e6
        return Priced(cost=round(cost, 8), known=True, source=p.source, model_key=key, flags=tuple(dict.fromkeys(flags)))

    def describe(self, today=None):
        out = {
            "version": self.table_version,
            "as_of": self.as_of.isoformat(),
            "overlaid": self.overlaid,
            "unit": "USD per million tokens",
            "models": {
                key: {
                    "input_per_mtok": p.input, "output_per_mtok": p.output, "cache_read_per_mtok": p.cache_read,
                    "cache_write_per_mtok": p.cache_write, "source": p.source,
                }
                for key, p in sorted(self.rows.items())
            },
            "unknown_model": "recorded with a null cost and flagged; never priced at zero",
        }
        if today is not None:
            out["age_days"] = (today - self.as_of).days
        return out
