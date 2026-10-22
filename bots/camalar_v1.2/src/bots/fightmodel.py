"""Pure fight model (no cambc, no imports): squad vs camp with emblems, shields, heals, stuns.

Replaces the flat "damage * health" comparison. Everything cooldown-based is
counted per cast over the fight length T = camp_hp / dps:

  * heal / shield: casts = 1 + (T - 1) // 8 (8-turn cooldown). A shield only absorbs
    what the camp can deal while it lasts: min(shield, SHIELD_TURNS * incoming).
  * stun: a single stun removes 1/n_monsters of the group's damage for one turn,
    an area stun the whole group (ASSUMPTION: a stunned camp does not attack).
  * emblems: Monster +10% damage to camps, Jungle -30% and Durability -10% damage taken.
"""
COOLDOWN = 8
SHIELD_TURNS = 5
MONSTER_DMG = 0.10
JUNGLE_RED = 0.30
DURABILITY_RED = 0.10
STUN_COVER_CAP = 0.5


class SquadSummary:
    def __init__(self):
        self.dps = 0.0
        self.raw_hp = 0.0
        self.hp = 0.0            # health / damage-mitigation factor (emblems)
        self.heals = 0.0         # sum of heal amounts per cast
        self.shield_list = []
        self.stun1 = 0           # single-target stunners
        self.stun2 = 0           # area stunners

    def add(self, dps, hp, heal=0.0, shield=0.0, stun=0,
            monster=False, durability=False, jungle=False):
        mit = (1.0 - JUNGLE_RED if jungle else 1.0) * (1.0 - DURABILITY_RED if durability else 1.0)
        self.dps += dps * (1.0 + MONSTER_DMG if monster else 1.0)
        self.raw_hp += hp
        self.hp += hp / mit
        self.heals += heal
        if shield > 0:
            self.shield_list.append(shield)
        if stun == 1:
            self.stun1 += 1
        elif stun >= 2:
            self.stun2 += 1

    def evaluate(self, camp_hp, camp_dmg, n_mon=1):
        """(damage per turn, effective health, incoming damage per turn) for this fight."""
        camp_hp = max(camp_hp, 1.0)
        D = self.dps
        if D <= 0:
            return 0.0, max(self.hp, 1.0), camp_dmg
        T = camp_hp / D
        casts = 1 + int(max(T - 1.0, 0.0) // COOLDOWN)
        cover = (self.stun1 * casts / max(n_mon, 1) + self.stun2 * casts) / max(T, 1.0)
        incoming = camp_dmg * (1.0 - min(STUN_COVER_CAP, cover))
        scale = self.hp / self.raw_hp if self.raw_hp > 0 else 1.0
        cap = SHIELD_TURNS * incoming
        absorb = 0.0
        for s in self.shield_list:
            absorb += s if s < cap else cap
        health = self.hp + (self.heals + absorb) * casts * scale
        return D, max(health, 1.0), incoming

    def advantage(self, camp_hp, camp_dmg, n_mon=1):
        """> 0 when the squad wins; same shape as damage/camp_hp - camp_dmg/health."""
        D, H, inc = self.evaluate(camp_hp, camp_dmg, n_mon)
        return D / max(camp_hp, 1.0) - inc / H

    def ratio(self, camp_hp, camp_dmg, n_mon=1):
        D, H, inc = self.evaluate(camp_hp, camp_dmg, n_mon)
        return (D * H) / max(inc * max(camp_hp, 1.0), 1e-6)