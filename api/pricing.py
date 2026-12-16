"""
Total electricity price per kWh = (spot + supplier markup + grid fee + energy tax) x (1 + VAT)

config.json (all in öre/kWh EXCLUDING VAT, except vat_pct):

  "pricing": {
    "supplier_markup_ore": 0,     // your electricity contract's markup/påslag (incl. elcertifikat etc.)
    "grid_fee_ore": 0,            // variable grid transfer fee (överföringsavgift) from your grid operator
    "energy_tax_ore": 36.0,       // energiskatt 2026: 36.0 öre excl. VAT (26.4 in 46 northern municipalities)
    "vat_pct": 25
  }

The spot price from elprisetjustnu.se is the Nord Pool price converted to SEK and excludes VAT.
NOT included: fixed monthly fees, and any power-peak (effekt) tariff of your grid operator.
"""


class Pricing:
    def __init__(self, cfg: dict = None):
        c = cfg or {}
        self.markup = float(c.get("supplier_markup_ore", 0))
        self.grid   = float(c.get("grid_fee_ore", 0))
        self.tax    = float(c.get("energy_tax_ore", 36.0))
        self.vat    = float(c.get("vat_pct", 25)) / 100.0
        self.adders = self.markup + self.grid + self.tax

    @property
    def incomplete(self) -> bool:
        """True while markup and grid fee are both unset (the total is then a lower bound)."""
        return self.markup == 0 and self.grid == 0

    def total_ore(self, spot_ore: float) -> float:
        return (spot_ore + self.adders) * (1 + self.vat)

    def total_from_sum(self, spot_sum_ore: float, kwh: float) -> float:
        """spot_sum_ore = sum(kWh x spot öre/kWh) over a period; returns total öre for `kwh`."""
        return (spot_sum_ore + kwh * self.adders) * (1 + self.vat)

    def describe(self) -> dict:
        return {"supplier_markup_ore": self.markup, "grid_fee_ore": self.grid,
                "energy_tax_ore": self.tax, "vat_pct": round(self.vat * 100, 2),
                "incomplete": self.incomplete}
