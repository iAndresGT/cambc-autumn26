"""Fuel savers: cached wrappers for SDK calls that cost thousands of fuel each.

Measured costs: Ability.is_ready ~20k, valid_targets / is_cc / is_dash ... 4-6k each.
Ability kind and target mask never change for a slot, so they are cached forever;
readiness is cached until the champion casts / moves / attacks (common.touch()).

install() is idempotent and must run before the first turn plays.
"""
import cambc

from bots.common import vmemo, touch

_flags = {}


def install():
    ability = cambc.Ability
    if getattr(ability, "_camalar_fast", False):
        return
    ability._camalar_fast = True

    orig_has = ability.has
    orig_targets = ability.valid_targets
    orig_ready = ability.is_ready
    orig_use = ability.use

    def has(self, kind):
        if self._design:
            return orig_has(self, kind)
        key = (self._owner, self._slot, kind)
        value = _flags.get(key)
        if value is None:
            value = _flags[key] = orig_has(self, kind)
        return value

    def valid_targets(self):
        if self._design:
            return orig_targets(self)
        key = (self._owner, self._slot, "targets")
        value = _flags.get(key)
        if value is None:
            value = _flags[key] = orig_targets(self)
        return value

    def can_cast():
        return bool(cambc.me().can_cast())

    def is_ready(self):
        if self._design:
            return orig_ready(self)
        key = ("ready", self._owner, self._slot)

        def build():
            return self.info() is not None and self.cooldown() == 0 and vmemo("cancast", can_cast)

        return bool(vmemo(key, build))

    def use(self, target=None):
        try:
            return orig_use(self, target)
        finally:
            touch()

    ability.has = has
    ability.valid_targets = valid_targets
    ability.is_ready = is_ready
    ability.use = use
